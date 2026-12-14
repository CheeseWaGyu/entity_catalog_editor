# Entity Catalog Editor

Home Assistant のアドオンです。チェックリストで entity を選び、Muse Automation MCP
アドオンの `entity_catalog.yaml`（AI エージェントに見せてよい entity の許可リスト）を
更新します。各 entity には、エージェントにそのまま渡る `description`（説明文）と、
履歴の閲覧レベル `history.level`（off / summary / full）を付けられます。

一覧は **Area（部屋）別にグループ表示**されます（v0.3.0）。Area / Floor / Label は
Home Assistant 本体の Registry から取得して表示するだけで、このエディタでは
変更できません（正本は HA 本体。「設定 > エリア・ラベル・ゾーン」で設定してください）。
HA で Area 未設定の entity は「未割り当て」グループに分けて表示され、各 entity には
domain と label のチップが付きます。検索はエリア名・ラベル名でも引けます。
カタログ YAML の旧 `area:` キーは廃止され、保存時に落とされます。

v0.3.2: 所属情報の取得を、entity ごとの取得から `areas()` / `area_entities()` と
`labels()` / `label_entities()` による集合側の一括取得（2リクエスト）に変更しました
（旧方式は実機で全件 null になる問題があったため）。UI も軽量化しています:
グループの行は開いたときに初めて構築し、検索は 250ms デバウンス + 対象の
切り替え（既定は entity_id を含まない「エリア・ラベル・名前」）に対応しました。
各行には Area チップ（階付き）も表示されます。

## なぜ `all_addon_configs:rw` が必要なのか

編集対象の `entity_catalog.yaml` は、本アドオンではなく **Muse Automation MCP
アドオンの設定ディレクトリ**（`/addon_configs/<repo-hash>_muse_automation_mcp/`）に
あります。Home Assistant のアドオンが他アドオンの設定ディレクトリへ書くには
`all_addon_configs` マッピングが必須で、これ以外の方法では対象ファイルに届きません。
そのため map はこの形にしています。

書き込み先は設定値をそのまま信頼せず、**コードで許可範囲を強制**します（v0.2.2）。
保存前に解決済みパスを検証し、次を全て満たさない `catalog_path` は読み書きを
拒否します（保存は HTTP 500 で失敗し、ファイルは一切開きません）。

- 許可ルート（既定 `/addon_configs`）の内側にあること
- ファイル名が `entity_catalog.yaml` であること
- 直上のディレクトリ名が `muse_automation_mcp` または `*_muse_automation_mcp`
  （＝ Muse Automation MCP の設定ディレクトリ）であること

許可ルートは環境変数 `CATALOG_ALLOWED_ROOT` で上書きできますが、これは
テストが一時ディレクトリへ向けるためのもので、本番のアドオンでは使いません。

## `/share` へのミラー（v0.3.5）

Home Assistant Core は `/addon_configs` を読めないため、Core 側のツール
（Varco パネルの entity 説明ポップアップ等）がカタログの説明文を読めるよう、
保存のたびにカタログのコピーを `/share/entity_catalog.yaml` へ置きます
（起動時にも既存カタログを同期するので、再保存は不要です）。そのため
map に `share:rw` を追加しています。ミラー先はオプション `mirror_path` で
変更でき、空文字で無効化できます。ミラー先もコードで許可範囲を検証し
（`/share` 配下・ファイル名は `entity_catalog.yaml`・本体と別パス）、
ミラーに失敗してもカタログ保存自体は成功し、画面に警告が出ます。

書き込み自体も、一時ファイルへ書いてから `os.replace` で差し替える原子的方式で、
書き込みや差し替えに失敗しても既存カタログは元のまま残ります（差し替え前に
`.bak` バックアップも取ります）。

## アクセス制御

- パネルは **`panel_admin: true`** で、Home Assistant の管理者だけに表示されます
  （MCP 側の承認パネルと同じ扱い）。カタログは「AI に何を見せ、何の履歴まで
  見せてよいか」を決める信頼境界なので、編集できる人を管理者に絞っています。
- アプリ自体に独自のログイン機構はありません。**Ingress 経由でのみ**開いてください。
  ポート（8099）はアドオンの `ports` には出しておらず、Supervisor 経由の
  Ingress アクセスだけを想定しています。
- 保存 API はサーバー側で entity_id の厳格な形式検証と、HA に実在するか
  既存カタログに載っているかの照合を行い、不正な ID は保存全体を 400 で拒否します。
  リクエストサイズ（1MB）と選択件数（1000件）にも上限があります。
- 書き込み先パスもコードで許可範囲を検証します（上記「なぜ all_addon_configs が
  必要なのか」参照）。検証・保存失敗時に既存カタログが変わらないことは
  自動テスト（`tests/test_validation.py`）で確認しています。

## 注意が必要なドメイン

- `lock` / `cover` / `alarm_control_panel`: 物理的な影響があるため UI で警告します。
- `device_tracker` / `person`: 履歴が summary でも、滞在時間や遷移時刻から
  行動パターンが推測できるため、summary / full のどちらでもプライバシー注意を表示します。
- `camera`: 履歴 level が full のとき警告を表示します。
