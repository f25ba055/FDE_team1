# 印刷業務モック

Flask と SQLite で、見積依頼から納品確認までを同じ案件 ID で追うローカルデモです。

## 動作環境

| 項目 | 必要なもの |
| --- | --- |
| 実行するPC | Python とブラウザを使えるローカルPC。確認済みの環境は Linux（x86_64） |
| Python | 動作確認は Python 3.14.4。仮想環境に標準の `venv`、依存関係のインストールに `pip` を使用 |
| Webアプリ | Flask 3.1系。画面は Jinja2、HTML、CSS、JavaScript で構成 |
| データベース | Python 標準の `sqlite3` を使用。確認済みの SQLite は 3.46.1 |
| ブラウザ | Chrome で一連の操作を確認済み。部署切り替えなどに JavaScript を使用 |
| 通信 | 依存関係の初回インストール時にインターネット接続が必要。起動後は同じPCのブラウザから `localhost` に接続 |

## セットアップ

### 1. アプリを取得する

Git が使える端末で、統合済みの `dev` ブランチを取得します。取得済みの場合は `app.py` と `requirements.txt` があるディレクトリで手順2から進めます。

```bash
git clone --branch dev https://github.com/f25ba055/FDE_team1.git
cd FDE_team1
```

### 2. 仮想環境を作成して起動する

**macOS / Linux**

```bash
python3 --version
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m flask --app app run
```

**Windows PowerShell**

```powershell
py -3 --version
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m flask --app app run
```

### 3. ブラウザで開く

端末に `Running on http://127.0.0.1:5000` と表示されたら、[http://127.0.0.1:5000](http://127.0.0.1:5000) を開きます。ホームに印刷業務システムが表示され、初回起動時は「全体フロー」タブに架空の案件が1件表示されます。

終了するときは、起動した端末で `Ctrl+C` を押します。次回は手順2の最後の起動コマンドで再開できます。

### データの保存先

初回起動時にプロジェクト直下へ `database.db` を作成します。このファイルに案件や工程が保存され、再起動後も登録済みデータを引き継ぎます。デモには架空の顧客情報を使ってください。

### 起動できない場合

| 症状 | 確認すること |
| --- | --- |
| Python コマンドが見つからない | Python が入っているか確認します。Windows で `py` が使えず `python` が使える場合は、手順2の最初の2行で `py -3` を `python` に置き換えます。 |
| Flask が見つからない | 仮想環境の Python で `-m pip install -r requirements.txt` を再実行します。 |
| ポート5000が使用中と表示される | 起動コマンドの末尾に `--port 5001` を加え、[http://127.0.0.1:5001](http://127.0.0.1:5001) を開きます。 |
| SQLite ファイルを開けない | プロジェクトのディレクトリに書き込み権限があるか確認します。 |

## 操作の流れ

1. **営業**が「営業の作業」タブから見積依頼を登録します。制作に納期確認が届きます。
2. **制作**が依頼一覧から案件を開き、回答納期を登録するか、理由を記入して差し戻します。差し戻し後は営業から再依頼できます。
3. **営業**が見積を進め、値引き承認が必要な場合は依頼内容を入力します。**経理**が承認すると受注登録に進み、差し戻すと営業の見積工程に戻ります。
4. **営業**が外部で受けた発注を確認し、注文番号と納品先を登録します。
5. **制作**が電子作業指示書を参照し、印刷・加工の開始と完了を記録します。
6. **出荷**が全数の出荷を登録し、**営業**が顧客への納品を確認します。

## デモ用の業務ルール

- 値引き承認の要否は営業が選択します。納期の調整、見積の送付、顧客からの発注・納品確認はシステム外で行い、必要な結果を登録します。
- 営業が案件の基本情報を変更すると、案件 ID を保ったまま版が進み、制作への納期確認からやり直します。旧版の回答・承認は履歴に残ります。出荷登録後は案件の基本情報を確定します。
- 全数を一度に出荷する通常フローを扱います。工程と依頼の履歴日時は UTC で表示します。
- 部署切り替えはデモ用です。更新処理は選択中の部署と工程を照合します。

## フロントとの接続

画面は Flask の Jinja2 テンプレートとして描画します。共通ナビゲーションと部署切り替えは [base.html](templates/base.html)、案件項目の入力欄は [project_fields.html](templates/project_fields.html) にあります。リンクやフォームの送信先は、各テンプレートの `url_for()` を参照してください。

| 画面 | GET パス | 主なテンプレート変数 |
| --- | --- | --- |
| [ホーム](templates/index.html) | `/` | `pending_requests`、`my_projects`、`other_projects` |
| [自部署の作業](templates/work.html) | `/work` | `my_projects` |
| [案件詳細](templates/detail.html) | `/projects/<project_id>` | `project`、`process`、`owner`、`current_request`、`project_requests`、`history`、`shipment` |
| [確認・承認依頼一覧](templates/requests.html) | `/requests` | `project_requests`（選択中の部署が送受信した依頼） |
| [全体フロー](templates/flow.html) | `/flow` | `projects` |
| [工程表](templates/schedule.html) | `/schedule` | `days`、`rows`（直近7日間の実績、UTC） |
| [台帳](templates/ledgers.html) | `/ledgers?sheet=<key>` | `sheets`、`sheet`（受付・受注・工程・出荷・納品明細） |
| [印刷用作業指示書](templates/work_order.html) | `/projects/<project_id>/work_order` | `work_order` |

全画面で `department`（選択中の部署）、`departments`（部署コードと表示名）、`steps`（工程コードと表示名・担当部署）、`pending_count`（受信した未対応依頼の件数）を参照できます。案件詳細では `process` が空の場合に「納品完了」を表示します。

| 操作 | POST パス | フォーム項目 |
| --- | --- | --- |
| 部署切り替え | `/department` | `department` に `sales`、`production`、`accounting`、`shipping` のいずれか。表示中の画面に戻るために `page`、該当する場合は `project_id` や `sheet` を送信 |
| 案件登録 | `/projects` | `customer_name`、`product`、`spec`、`quantity`、`due_date`、任意の `note` |
| 案件編集 | `/projects/<project_id>/edit` | 案件登録と同じ項目と、表示時点の `project.revision` を `revision` として送信 |
| 依頼への回答 | `/requests/<request_id>/answer` | `result` に `answered`（回答）、`approved`（承認）、`rejected`（差し戻し）のいずれか。納期を回答する場合は `confirmed_due_date`、差し戻す場合は理由を `answer` に入力 |
| 工程の更新 | `/projects/<project_id>/progress` | `process_id`（表示時点の `process.id`）、`action`、下表の追加項目 |

| `action` | 担当 | 追加項目 |
| --- | --- | --- |
| `retry_due` | 営業 | 差し戻された `current_request.id` を `request_id` として送信。再依頼の内容は `message` |
| `quote` | 営業 | `approval=required` または `not_required`。承認が必要な場合は `message` も必須 |
| `order` | 営業 | `order_number`、`delivery_address` |
| `start_production`、`finish_production` | 制作 | なし |
| `ship` | 出荷 | 案件数量と同じ `quantity` と `shipped_on`。 `carrier` と `tracking_number` は任意 |
| `deliver` | 営業 | なし |

日付は `YYYY-MM-DD`、数量は1〜999999999の整数を送信します。案件の作成・編集、依頼の回答、工程の更新に成功すると HTTP 303 で案件詳細に移動します。入力エラーは 400、担当外の操作は 403、案件や依頼が見つからない場合は 404、画面を開いた後に版や工程が変わって操作できなくなった場合は 409 になります。

台帳と作業指示書のうち、営業担当者名や設備などシステムで記録していない項目は空欄で表示します。

## テスト

手順2と同じ仮想環境の Python に `-m unittest discover -s tests -v` を付けて実行します。テストは一時的な SQLite データベースを使います。
