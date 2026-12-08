# base-maintenance

S3 に届く最新の CSV を、BASE のショップで販売中の「デジタルコンテンツ」のファイルへ自動で差し替えます。
GitHub Actions で定期実行するので、サーバー常駐は不要です。

```
S3 (新しい CSV) ──▶ GitHub Actions (毎時) ──▶ BASE 管理画面 (ブラウザ自動操作でファイル差し替え)
                       │  config/mapping.csv で「どの CSV → どの商品」を判定
                       ├─ 反映済みの目印(ETag)を S3 の state.json に保存 → 変更があった分だけ処理
                       └─ BASE のログイン済みセッションを S3 の session.json に保存して使い回す
                          (メール認証は手元で1回だけ人が行う)
```

> **BASE 公式 API では、デジタルコンテンツのファイルを差し替えられません。**
> そのため管理画面を Playwright(ヘッドレス Chromium)で操作します。BASE 側の画面が変わると調整が必要になることがあります。

## 重要: 本番の BASE 画面での初回確認が必須

- ログイン画面(`#mail` / `#pass` / 「ログイン」ボタン)は実画面で確認済みです。
- **ログイン後の商品編集画面(デジタルコンテンツ欄)は、ショップのログインが必要なため未確認です。** 開発中は画面を模したモックで流れだけをテストしています。
- 初回は必ず下記「初回セットアップ」の手順 5(`dry-run` → `inspect` → 1商品で実行)で確認してください。
- **BASE のログインにはメール認証が必要**なため、Actions がパスワードでログインすることはできません。人が手元で認証したセッションを保存して使い回します(下記)。セッションがどれくらいの期間有効かは、実際に運用してみないと分かりません。

## 初回セットアップ

### 1. リポジトリの公開設定
- **public のまま使う場合**: Actions の無料枠は無制限です。ただしログと artifact は誰でも見られます。そのため、管理画面のスクリーンショット(`debug`)は **public では保存しないようにしてあります**(`inspect` の結果もログの文字出力だけになります)。画面の調整が必要になったら、一時的に private にしてください。ログには CSV の中身(氏名・電話・メール)は出しません。出すのは件数・金額・商品IDだけです。変数(`vars.`)の値はマスクされずログに出ます。ロール ARN のアカウントIDが気になるなら `AWS_ROLE_ARN` を Secret にして、ワークフローの `vars.AWS_ROLE_ARN` を `secrets.AWS_ROLE_ARN` に変えてください。
- **private にする場合**: 無料枠は月 2,000 分です。何も差し替えない回は約 30 秒〜1 分で終わるので、毎時実行で月 600〜700 分が目安です。足りなければ `cron` を間引いてください(例: `"17 */3 * * *"`)。

### 2. AWS: GitHub から S3 を読める IAM ロールを作る(アクセスキー不要の OIDC)
1. IAM → ID プロバイダ → `token.actions.githubusercontent.com`(Audience: `sts.amazonaws.com`)を追加(未作成の場合)
2. IAM ロールを作成し、信頼ポリシーを次のようにする(`<ACCOUNT_ID>` を置き換え)。**`sub` はオーナーIDとリポジトリIDつきの書式です**(普通の `repo:owner/repo:…` では一致せず、`Not authorized to perform sts:AssumeRoleWithWebIdentity` になります)。このリポジトリの値は下記のとおり。`main` ブランチで動かすので `refs/heads/main` が必須で、開発ブランチで試すときだけ2行目も足します。
   ```
   repo:kumechang@9942779/base-maintenance@1464965064:ref:refs/heads/main
   repo:kumechang@9942779/base-maintenance@1464965064:ref:refs/heads/claude/intelligent-volta-ry45w9   (試験用)
   ```
   すでに別のリポジトリ用のロールがある場合は、その信頼ポリシーの `sub` の配列に上の値を足せば再利用できます(ただし、そのロールの権限が広い場合は、このツール専用のロールを分けるほうが安全です)。
   ```json
   {
     "Version": "2012-10-17",
     "Statement": [{
       "Effect": "Allow",
       "Principal": {"Federated": "arn:aws:iam::<ACCOUNT_ID>:oidc-provider/token.actions.githubusercontent.com"},
       "Action": "sts:AssumeRoleWithWebIdentity",
       "Condition": {
         "StringEquals": {
           "token.actions.githubusercontent.com:aud": "sts.amazonaws.com",
           "token.actions.githubusercontent.com:sub": [
             "repo:kumechang@9942779/base-maintenance@1464965064:ref:refs/heads/main"
           ]
         }
       }
     }]
   }
   ```
3. 権限ポリシー(CSV の読み取りと、状態ファイルの読み書きだけ):
   ```json
   {
     "Version": "2012-10-17",
     "Statement": [
       {"Effect": "Allow", "Action": ["s3:GetObject"], "Resource": "arn:aws:s3:::<BUCKET>/*"},
       {"Effect": "Allow", "Action": ["s3:ListBucket"], "Resource": "arn:aws:s3:::<BUCKET>"},
       {"Effect": "Allow", "Action": ["s3:PutObject"], "Resource": "arn:aws:s3:::<BUCKET>/.base-sync/*"}
     ]
   }
   ```
   CSV 側には書き込み権限を与えません。状態ファイル(`.base-sync/state.json`)を別バケットに置きたい場合は、変数 `STATE_S3_URI` に `s3://別バケット/パス` を指定してください。

> `shops/<モール>/<モール>_latest.csv`(最新)と `…_YYYYMMDD.csv`(履歴)の構成は、CSV をアップロードしている側のワークフロー(shoplist-crawler)に合わせています。バケットは「パブリックアクセスをすべてブロック」にしてください(CSV に個人情報が含まれるため)。

### 3. GitHub に設定を登録する
Settings → Secrets and variables → Actions → Variables

| 名前 | 内容 |
|---|---|
| `AWS_ROLE_ARN` | 手順 2 のロール ARN |
| `AWS_REGION` | 省略時 `ap-northeast-1` |
| `S3_BUCKET` | CSV が届くバケット名 |

BASE のパスワードは GitHub には登録しません(メール認証が必要でパスワードだけでは入れないため)。

### 3.5 BASE にログインしてセッションを保存する(手元PCで1回)
メール認証を人が行い、ログイン済みのセッションを S3 に保存します。手元に Python と AWS の認証情報(上記バケットの `.base-sync/` に書き込める権限)が必要です。
```bash
pip install -r requirements.txt && python -m playwright install chromium
export PYTHONPATH=src S3_BUCKET=<bucket>
python -m base_sync login-local --upload
```
ブラウザが開くので、メール/パスワードを入力し、届いたメールの認証(コードまたはリンク)を完了して管理画面が表示されたら、ターミナルで Enter を押します。セッションは `s3://<bucket>/.base-sync/session.json` に暗号化(SSE-S3)して保存されます。
- AWS の認証情報を手元に置きたくない場合は、`--upload` なしで実行して作られる `storage_state.json` を、AWS コンソールから同じ場所へアップロードしてください。
- このセッションは **BASE 管理画面にログインできる権限そのもの**です。バケットは非公開にし、`.base-sync/` へのアクセスは上記ロールと自分だけに絞ってください。リポジトリにはコミットしないでください(`.gitignore` 済み)。
- 実行のたびに、更新されたセッションを S3 に書き戻して有効期限を延ばします。差し替えがない日も、毎日1回 `keepalive`(管理画面を開くだけ)が走ります。

### 4. 対応表 `config/mapping.csv` を書く
```csv
s3_key,base_item_id,upload_name
csv/products-*.csv,123456789,products.csv
csv/sales-latest.csv,123456790,
```
- `s3_key`: S3 キー。`*` `?` が使えます。複数ヒットした場合は **LastModified が最新の 1 件**を採用(日付入りファイル名にも対応)。
- `base_item_id`: BASE 管理画面で商品を開いた URL(`.../items/edit/<数字>`)の数字。
- `upload_name`: BASE に載せるファイル名。省略すると S3 キーのファイル名。`*` を含むキーでは必須です。
- 1 つの商品に複数の行は書けません(重複はエラー)。

### 5. 動作確認(必ずこの順で)
Actions タブ → 「S3 → BASE 差し替え」→ Run workflow
1. `mode = dry-run`: S3 と対応表の突き合わせだけ(BASE は触りません)。差し替え対象が想定どおり表示されるか確認。
2. `mode = keepalive`: 保存したセッションで管理画面に入れるか確認。
3. `mode = inspect`、`item = <商品ID>`: 保存したセッションで商品編集画面を開き、`debug` artifact にスクリーンショットと HTML を保存、ファイル入力欄とボタンの一覧をログに出します。デジタルコンテンツ欄が見つかることを確認。
4. 対応表を **1 商品だけ**にして `mode = sync` で実行 → BASE 管理画面で差し替わったか目視確認。問題なければ全商品を対応表に。以後は毎時の自動実行です。

## 画面の作りが想定と違うとき(Variables で調整)
コードを直さずに、次の Variables で合わせられます。`inspect` の出力を見て設定してください。

| 名前 | 用途 |
|---|---|
| `BASE_FILE_INPUT_SELECTOR` | デジタルコンテンツのファイル入力欄の CSS セレクタ(未設定時は「デジタルコンテンツ」等の文言が近くにある、画像用でない `input[type=file]` を自動判定。1 件に決まらないとエラー) |
| `BASE_DELETE_FILE_SELECTOR` | 既存ファイルの「削除」ボタン(アップロードで置き換わらず、先に削除が必要な場合) |
| `BASE_SAVE_SELECTOR` | 保存ボタン(未設定時は「保存/更新/登録」のボタンを探す) |
| `BASE_ITEM_EDIT_URL` | 商品編集ページの URL。既定 `https://admin.thebase.com/items/edit/{item_id}` |

保存後は商品編集ページを再読み込みし、アップロードしたファイル名が表示されていることまで確認して成功扱いにします(確認できなければ失敗)。

## 自動ログイン(メール認証を Gmail API で自動処理する)
セッションが切れたり、書き込み権限(保存の通信が HTTP 403 になる状態)を失ったりしたとき、Actions が自分でログインし直します。
BASE から届く認証メール(コード/リンク)を、Gmail API の**読み取り専用**権限で読み取ります。メールの送信・削除・変更はできません。
認証メールの本文・コード・メールアドレスはログに出しません(画面の様子は、伏せ字にした文字だけを `[login:...]` の行で出します)。

**動き**
- 保存済みセッションが S3 にない/期限切れ → 自動でログインし直して、新しいセッションを S3 に保存
- 保存(PUT)が 401/403 で拒否された → 自動でログインし直して、その商品をもう一度だけ試す
- `sync.yml` の手動実行で `mode=login-auto` を選ぶと、いつでもログインし直せます(手元の `login-local` の代わり)

**設定(1回だけ)**
1. Google Cloud コンソールでプロジェクトを作り、「Gmail API」を有効にする。
2. 「OAuth 同意画面」を作る(ユーザーの種類は「外部」)。**公開ステータスを「本番環境」にする**(「テスト」のままだとリフレッシュトークンが7日で失効します。個人利用なら審査は不要で、「未確認のアプリ」の警告が出るだけです)。スコープに `gmail.readonly` を追加。
3. 「認証情報」→「OAuth クライアント ID」→ 種類「デスクトップ アプリ」を作り、クライアント ID とシークレットを控える。
4. 手元の PC で次を実行し、ブラウザで BASE のメールが届く Gmail アカウントを選んで「読み取り」を許可する。ターミナルに `GMAIL_REFRESH_TOKEN` の値が出ます。
   ```bash
   GMAIL_CLIENT_ID=... GMAIL_CLIENT_SECRET=... python -m base_sync gmail-auth
   ```
5. GitHub の Settings → Secrets and variables → Actions に、次の **Repository secrets** を登録する。
   `BASE_EMAIL`(BASE のログインメール) / `BASE_PASSWORD` / `GMAIL_CLIENT_ID` / `GMAIL_CLIENT_SECRET` / `GMAIL_REFRESH_TOKEN`
6. Actions の「S3 → BASE 差し替え」を `mode=login-auto` で手動実行して、`自動ログイン: OK` と出れば完了。

BASE のログイン画面の作り(認証コードの入力欄か、確認リンクか)は実画面でしか確認できないため、初回は `[login:step1]` の行を見て調整が必要になることがあります。

## セッションが切れたとき
`session-expired` というエラーでジョブが赤くなり、GitHub から通知が届きます(`debug` の `session-expired.png` も保存されます)。手順 3.5 の `login-local --upload` をもう一度実行すれば復旧します。頻繁に切れる場合(たとえば数日おき)、この方式は運用の手間が大きいので、次のどちらかを検討してください。
- 認証メールを自動で読み取る(IMAP / Gmail API などでコードやリンクを取得)。メールボックスへのアクセス権をもう1つ預けることになります。
- GitHub Actions ではなく、手元の PC や小さな VM に常駐させて、同じコマンドを cron で実行する(ブラウザのログイン状態を保てます)。

## 動作の仕様
- 「反映済み」の判定は S3 の ETag(と、対応キー)。同じ CSV を二重に差し替えません。反映するたびに `.base-sync/state.json` を更新するので、途中で失敗しても反映済みの分はやり直しません。
- ダウンロード時に ETag を指定し、一覧取得後に CSV が上書きされていたら失敗させます(次回実行で最新を再取得)。
- 0 バイトのファイルは BASE へ送りません。CSV の中身は加工せず、そのまま渡します。
- 1 商品の失敗で他の商品は止まりません。失敗があればジョブは赤くなり、GitHub の通知(メール等)が届きます。
- 対応表にあるのに S3 に一度もファイルが無い場合(キーの打ち間違いの疑い)はエラーにします。
- 手動で BASE 画面を更新した場合、その商品は S3 が変わるまで再度は上書きされません。強制的にやり直したい場合は `state.json` から該当商品を削除してください。

## ローカルでの実行・テスト
```bash
pip install -r requirements-dev.txt
python -m playwright install chromium
python -m pytest
```
```bash
export PYTHONPATH=src S3_BUCKET=<bucket>   # AWS 認証情報も必要。事前に login-local --upload でセッションを保存
python -m base_sync plan
python -m base_sync run --dry-run
HEADLESS=0 python -m base_sync inspect --item <商品ID>   # ブラウザを表示して確認
```

## 商品画像の生成
`config/images.csv` に1行1枚で書くと、BASE の商品画像(1280×1280 の PNG)を作ります。

```csv
filename,category,name,areas,count,price,kind
chugoku.png,地域別,中国地方,"岡山県、広島県、鳥取県、島根県、山口県","約3,000件",2000,
```
- `areas` は「、」区切りで、3つずつ自動で改行されます。`count` と `areas` は空欄でも構いません。`kind` を省略すると「CSVデータ」です。
- 長い見出し(`category` 6文字以上、`name` 10文字以上)は、はみ出さないよう自動で縮小します。
- 作り方: Actions の「商品画像の生成」を手動実行して artifact `product-images` をダウンロード、または手元で次のとおり。
  ```bash
  sudo apt-get install -y fonts-noto-cjk   # 日本語フォント(Mac/Windows は不要)
  PYTHONPATH=src python -m base_sync images --out images
  ```
- 画像を BASE の商品に自動で登録する機能はまだありません(生成のみ)。

## 新規商品の準備(件数・金額・商品画像)
S3 の CSV から、商品登録に必要な情報を一括で作ります。

1. `config/products.csv` に1行書く(`s3_key`, `source`=データ取得元(例: au), `name`=商品名の後半(例: データリスト))
2. 実行: `PYTHONPATH=src S3_BUCKET=<bucket> python -m base_sync prepare`(AWS 認証情報が必要)
3. `products/<slug>/` に `image.png`(商品画像)と `product.json`(商品名・説明文・件数・金額)ができます。

- **件数**: CSV のデータ行数(ヘッダー行・空行を除く。UTF-8 / Shift_JIS 自動判別)
- **金額**: 件数 × 0.7 円を 100 円単位で切り捨て(例: 123,456件 → 86,400円)。143件未満は 0 円になるためエラー
- **商品画像**: データ取得元 / データ形式 / 件数 / 金額を載せたダーク基調のデザイン(`images.csv` で `template=modern` を指定しても作れます)

## BASE への新規登録(デジタルコンテンツ商品)
`config/products.csv` の商品を、BASE にデジタルコンテンツ商品として新規登録します(登録ページ `…/shop_admin/items/add?itemType=digital` を自動操作)。

- Actions の「新規商品の登録(BASE)」を手動実行します。**最初は `dry_run = true`(既定)** で、登録予定(商品名・金額・在庫・公開/非公開・ファイル名)をログで確認してください。
- 問題なければ `dry_run = false` で実行します。**既定は非公開で登録**されるので、BASE 管理画面で内容を確認してから公開してください(`publish = true` で公開状態で登録することもできます)。
- 登録する内容: 商品名 / 商品説明 / 価格 / 在庫(既定 9999) / 商品画像(自動生成) / CSV ファイル。登録後に編集ページを開き直して、商品名・価格・ファイル名を確認します。
- 登録済みの商品は S3 の `state.json` に記録され、二重登録されません。
- カテゴリは `products.csv` の `category` 列で、**すでにあるカテゴリ名**を指定できます(未作成のカテゴリは作れないので、先に BASE 管理画面で作成してください)。空欄ならカテゴリなしで登録します。
- **説明文の項目**: CSV の**実際に値が入っている列だけ**を載せます(全行が空欄の列は自動で除外)。
- **サンプルデータ**: CSV の上から5件を、元と同じ文字コード・BOM・改行で切り出し、公開用バケット(既定 `listshop-sample`、変数 `SAMPLE_BUCKET` / `SAMPLE_REGION` で変更可)の `sample_<ファイル名>.csv` に保存して、その公開URLを説明文に載せます。保存後に公開URLから実際に取得できることを確認し、取得できなければ BASE を触らずに止まります。実行するロールに、このバケットへの `s3:PutObject` 権限が必要です。サンプルには**実データの先頭5件(実在店舗の連絡先)**が入る点に注意してください。
- 登録後にログへ出る `config/mapping.csv` の1行を追記すると、以後は S3 の CSV が更新されるたびに、このツールが自動で差し替えます。
- **登録済み商品の更新**: 手動実行で `update = true` にすると、登録済みの商品の**商品名・金額・説明文・カテゴリ**を最新の内容に更新します(ファイルは変更しません)。`publish = true` を併せて指定すると公開状態にします。
- **自動更新(sync)**: `config/products.csv` に載っている商品は、CSV を差し替えるたびに、**商品名(約N件)・金額(件数×0.7円)・説明文(データ取得日・件数・項目・サンプル)も新しい CSV に合わせて更新し、公開状態にします**(Variables の `SYNC_PUBLISH=0` で公開への切り替えだけ止められます)。サンプルデータも作り直して公開します。**商品画像(件数・金額・取得日入り)は自動では差し替えません**(画像の差し替え画面が未確認のため)。必要なときは画像を作り直して管理画面から差し替えてください。

## Yahoo!ショッピングのカテゴリー別商品の差し替え(`yahoo-refresh`)

S3 の `shops/yahoo/yahoo_latest.csv`(店舗×カテゴリーの行)から、`config/yahoo_groups.csv` の対応表に従ってグループ(= BASE の商品)ごとのファイルを作り、
`config/yahoo_products.csv` の商品のデータ(ZIP)・商品画像・件数・価格・説明文を差し替えます。GitHub Actions の「Yahoo カテゴリー別商品の差し替え」から実行します。

- 1店舗 = 1行(URL で重複を除く)。1店舗が複数のカテゴリーに出ているときは、「カテゴリー」列に ` | ` でつないで入れます。
- 価格 = 件数(100件単位に四捨五入)×0.7円を100円単位で切り捨て。`yahoo_products.csv` の `price` に数字を書いた商品(全件データ)はその金額で固定。
- `base_item_id` が空欄の商品(嗜好品)は新規登録(公開・在庫99・カテゴリ「Yahoo!ショッピング」・サンプル上から5件)。商品IDは状態ファイルに記録され、次回からは更新になります。
- 全件データ(group = `全件`)は `mode=image` で、商品画像だけ差し替えます(データ・商品名・説明文・価格は今のまま。画像には今の件数と価格を載せ、BASE の価格と違えば止まります)。
- 対応表は「第1階層」で割り当てます。`ドリンク、水、お酒/お酒` のように「第1階層/第2階層」で書くと第2階層だけ別グループにできます。内訳は `sync.yml` の `yahoo-stats`(item に第1階層の名前)で確認できます。
- まず `dry_run=true`(既定)で内容と商品画像(成果物 `yahoo-images`)を確認し、`item` に商品IDまたはグループ名を入れて1商品だけ試してから、全体を実行します。

### 自動で入れ替える(S3 を毎時ウォッチ)

- **Yahoo**: `.github/workflows/yahoo-auto.yml` が毎時47分(UTC)に S3 の `shops/yahoo/yahoo_latest.csv` を確認し、更新されていたら、カテゴリー別の商品と全件データの商品を自動で入れ替えます(`yahoo-refresh --auto`)。更新がなければ数十秒で終わります。S3 のファイルが作り直されただけで、商品ごとのデータの中身が前回と同じなら、BASE は触りません(中身の指紋を状態ファイルに記録して比べます)。
- **au PAY マーケット・カラーミーショップ**: `sync.yml` が毎時17分(UTC)に `config/mapping.csv` の S3 ファイルを確認し、更新されていたらファイル・商品名・価格・説明文・画像を入れ替えます。カラーミーショップの価格は `config/products.csv` の `price` で ¥11,000 に固定しています(店舗数が大きく変わったら見直す)。
- 失敗したときは、その実行が失敗(赤)になり、GitHub から通知が来ます。BASE のログインが切れたときは、手元で `login-local --upload` をやり直してください。
- 自動で入れ替えたくない商品がある間は、`config/yahoo_products.csv` / `config/mapping.csv` からその行を外してください。

## 地方別商品の差し替え(`region-refresh`)

Yahoo!ショッピング・カラーミーショップ・au PAY マーケットの CSV(`config/region_sources.csv`)を、**住所の都道府県で地方に分けて1つの CSV にまとめ**、
`config/regions.csv` の地方別商品(北海道・東北 / 関東 / 中部 / 近畿 / 中国 / 四国 / 九州・沖縄)のデータ(ZIP)・商品画像・商品名(約N件)・価格・説明文を差し替えます。
GitHub Actions の「地方別の商品」から手動でも実行できます(`dry_run` 既定オン)。

- 地方の分け方: 新潟県は中部、三重県は近畿(既存商品の説明文のとおり)。住所の先頭の都道府県で判定し、判定できない店舗(海外・住所なし等)は載せません(件数はログに出ます)。
- 1店舗 = 1行(モールと URL で重複を除く。Yahoo は1店舗が複数カテゴリーに出るので「カテゴリー」列に ` | ` でつなぐ)。同じ会社が複数のモールに出店している場合は、モールごとに別の行です(「取得元」列で区別)。
- CSV の列: 取得元・都道府県・URL・会社名（商号）・郵便番号・住所・代表者・ストア名・ストア名（フリガナ）・運営責任者・お問い合わせ電話番号・お問い合わせメールアドレス・カテゴリー(全行が空欄の列は除く)。北から順に並びます。
- 価格 = 件数(100件単位に四捨五入)×**0.7円**を100円単位で切り捨て(`regions.csv` の `price`。`rate:単価/単位` か固定の数字に変えられます)。
- 安全装置: 件数が今の商品名の約0.5〜3倍の範囲を外れると止まります(取得元のデータ欠けの検知)。確認のうえ `force` で通せます。
- **自動**: `.github/workflows/region.yml` が毎時57分(UTC)に3つの S3 ファイルを確認し、どれか1つでも更新されていたら地方別の商品を自動で入れ替えます。地方ごとのデータの中身が前回と同じなら、BASE は触りません。
- モールを増やすときは `config/region_sources.csv` に1行足すだけです(列に URL と 住所 があること)。

## 新しい括りの商品(`segment-refresh`)

Yahoo!ショッピング・カラーミーショップ・au PAY マーケットのデータと、Yahoo の詳細版(`yahoo_full_latest.csv`)から、次の商品を作って BASE に新規登録し、データが更新されたら自動で入れ替えます(`config/segments.csv`)。
GitHub Actions の「新しい括りの商品」から手動で実行します(`dry_run` 既定オン)。件数の確認は `sync.yml` の `segment-stats` でできます。

| 商品 | 中身 | 既定の基準 |
|---|---|---|
| 複数モール出店企業 | 2つ以上のモールに出店している会社を1社1行(出店モール・各モールの店舗URL・ストア名つき) | 会社名+都道府県が一致(株式会社/(株)・全角半角・記号の違いは同じ会社) |
| 人気ストア | Yahoo の評価が高い店舗(評価平均・評価件数つき。評価件数の多い順) | 評価300件以上・評価平均4.0以上 |
| 自社サイトあり | Yahoo の関連サイト(名前・URL)がある店舗 | 関連サイトの URL が入っている |
| 地方×ジャンル | その地方にあり、そのジャンルに出ている Yahoo 店舗(カテゴリー列はそのジャンルの中の分類) | 店舗数2,000以上の組み合わせごとに1商品 |

- 価格は `config/segments.csv` の `price`(既定は件数×0.7円を100円単位で切り捨て)。基準は `params` で変えられます。
- BASE にまだ無い商品は新規登録(公開・在庫99・サンプル上から5件)し、商品IDを状態ファイルに記録します。次回からは差し替えです。1回の新規登録は `max_new`(既定40)まで。
- カテゴリは BASE にある既存のものだけ使えます(人気ストア・自社サイトあり=Yahoo!ショッピング、地方×ジャンル=地域別。複数モールはカテゴリなし)。新しいカテゴリを使うときは、先に BASE の管理画面で作り、`segments.csv` の `category` に書いてください。
- 件数が今の商品名の約0.5〜3倍を外れると止まります(取得元のデータ欠けの検知)。`force` で通せます。
- 毎時27分(UTC)に `.github/workflows/segment.yml` が S3 の更新を確認し、更新があれば自動で入れ替えます(更新がなければ数十秒で終わります)。

## 構成
```
src/base_sync/
  mapping.py      対応表の読み込み・検証
  s3.py           最新オブジェクト探索 / ダウンロード / 状態(state)保存
  sync.py         差し替え計画の作成と実行
  base_client.py  BASE 管理画面の操作(Playwright)
  cli.py          plan / run / keepalive / inspect / login-local / images
  images.py       商品画像の生成(simple / modern)
  products.py     新規商品の準備(件数・金額・画像・商品情報)
  yahoo.py        Yahoo のカテゴリー別商品(グループ分け・ZIP・商品名/説明文)
  regions.py      地方別商品(住所→都道府県→地方、複数モールの統合)
  segments.py     新しい括り(複数モール・人気ストア・自社サイト・地方×ジャンル)のデータ組み立て
config/mapping.csv   対応表
config/images.csv    商品画像の定義
config/products.csv  新規商品の定義(prepare 用)
config/regions.csv / region_sources.csv  地方別商品と、そのデータの取得元
.github/workflows/sync.yml
tests/
```
