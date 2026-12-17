# Cube J1 MQTT(修正版)

サービスが終了した NextDrive Cube J1 を、Home Assistant の MQTT センサーとして使うためのツールです。
[tsuyopon123/cube-j1-mqtt](https://github.com/tsuyopon123/cube-j1-mqtt)(コミット `3bbb6bf`)をもとに、
上流のレビューで見つけた問題と、各フォークが実機で見つけた問題を直しました。
あわせて、**どの状態の Cube に挿しても同じ完成状態になるインストーラ**に作り直しています。

> [!WARNING]
> Cube J1 のシステム領域と純正サービスを書き換えます。内容を理解したうえで、自己責任で使ってください。
> **この修正版は実機では動作確認していません**(確認の範囲は「検証」の節を参照)。

## 取得できる値

| センサー | EPC | 単位 | HA device_class |
|---|---|---|---|
| 瞬時電力 | E7 | W | power |
| 積算電力量(正方向) | E0 × D3 × E1 | kWh | energy(total_increasing) |
| 積算電力量(逆方向) | E3 × D3 × E1 | kWh | energy(total_increasing) |
| 瞬時電流 R相 / T相 | E8 | A | current |

- メーターが「データなし」を示す値は送りません。たとえば単相2線式では T 相に 0x7FFE が入るので、T 相の電流は送りません。
- 積算電力量は、単位(E1)を一度受け取るまで送りません。単位が分からないまま送ると、HA の長期統計に大きな跳ねが残るためです。
- MQTT のトピックとエンティティ ID は上流と同じです。上流から入れ替えても、HA のエンティティと履歴はそのまま引き継がれます。

## 導入方法

1. `production_tool/config.json` を編集する(下の表を参照)。少なくとも `br_id`・`br_pwd`・`mqtt_host`・`ntp_server` は自分の環境に合わせる。Web UI を使う場合は `webui_password`(8文字以上)も設定する。
2. `production_tool/wpa_supplicant.conf` に Wi-Fi の SSID とパスワードを書く。
   USB から起動するたびに、この内容で Cube の Wi-Fi 設定を書き換えて読み込み直します(このとき Wi-Fi が一瞬切れることがあります)。見本のまま、または不正な内容なら、書き換えずに今の設定を残します。
3. FAT32 の USB メモリの直下に、`CubeJMTS.txt` と `production_tool/` フォルダをコピーする。
4. Cube に USB メモリを挿して電源を入れる。
5. LED の点滅で結果を確認する(下の表)。詳しい結果は、USB メモリの `cubej1_result.txt` に書かれます(ログの文言は英語です)。
6. **終わったら USB メモリを抜き、中身を消すか、鍵のかかる場所に保管してください**(Bルートの認証情報と Wi-Fi のパスワードが平文で入っています)。

USB メモリを挿したまま起動しても問題ありません。Wi-Fi 以外は、内容が同じなら何も書き換えず、サービスもそのまま動かし続けます。
Wi-Fi 設定は、USB から起動するたびに USB の内容で書き換えます。
`config.json` は扱いが違い、USB の `config.json` が前回導入したときと同じなら、Cube の `config.json`(Web UI で変えた設定を含む)をそのまま使います。USB の `config.json` を書き換えたときだけ、USB の内容で上書きします(前の設定は `config.json.bak` に残します)。

### インストーラが終わったときの LED

| LED | 意味 |
|---|---|
| 白 10回 | 導入完了 |
| 黄 10回 | 導入は完了したが、注意あり(`cubej1_result.txt` の WARN 行を見る) |
| 赤 10回 | 失敗。`/` は必ず読み取り専用に戻す。途中まで書き換えた状態で止まることがあるが、原因を直してもう一度実行すれば完成状態にそろう |
| シアン 10回 | アンインストール完了 |

ふだんの LED は純正ファームの表示のままです(青の点滅=起動中、緑の点灯=ネットワークに接続済み、など)。
上流のブリッジは通信のたびに LED を緑と青で点滅させ、消えたままにすることもありましたが、この版は LED に触れません。

### config.json

| キー | 説明 | 既定値 |
|---|---|---|
| `br_id` / `br_pwd` | Bルート認証 ID(英数32文字)/ パスワード(英数12文字) | (必須) |
| `mqtt_host` / `mqtt_port` | MQTT ブローカー(Home Assistant の IP など。例 `192.168.1.10`) | ― / 1883 |
| `mqtt_user` / `mqtt_pass` | MQTT の認証。使わないなら `""` | `""` |
| `device_id` | HA のデバイス識別子(英数字・`_`・`-`) | `cubej1` |
| `serial_port` | Wi-SUN モジュール | `/dev/ttyS1` |
| `poll_interval` | 取得間隔(秒、10〜3600) | 60 |
| `ntp_server` | 時刻合わせに使う NTP サーバー(Cube から届くもの。多くはルーター。例 `192.168.1.1`)。空なら時刻合わせをしない(導入時に警告) | `""` |
| `adb_mode` | `persistent`(常に有効)/ `boot`(今回の起動中だけ)/ `off`(無効) | `persistent` |
| `webui_user` / `webui_password` | Web UI のログイン。パスワードは8文字以上。**空のままだと Web UI は起動しません** | `admin` / `""` |
| `webui_port` | Web UI のポート(1024〜65535。5555・1883・8883 は不可。誤っていれば 8080 を使い、導入時に警告) | 8080 |
| `mqtt_keepalive` | MQTT keepalive(秒、30〜600) | 120 |
| `erxudp_timeout` | 1回の応答を待つ秒数(5〜60) | 15 |
| `rejoin_after_timeouts` | 何回続けて応答がなければ接続し直すか(1〜20) | 3 |
| `ntp_step_threshold` | これ以上ずれていたら時計を合わせる(秒) | 60 |
| `log_max_bytes` | `mqtt_bridge.log` の上限。超えたら `.1` に回す(`cube_guard.log`・`web_ui.log`・`install.log` は 300000 で固定) | 1000000 |

事前チェックで見本値かどうかを確かめるのは、Bルート(`br_id`/`br_pwd`)、Wi-Fi、見本の `mqtt_host`(`192.168.1.254`。上流と同じ見本値)、空の `ntp_server`、空の `webui_password` です。

> [!NOTE]
> Cube を置くネットワークから、MQTT ブローカー(`mqtt_host`)と NTP サーバー(`ntp_server`)に届くようにしてください。
> IoT 機器を別のセグメントに分けている場合は、ルーターやファイアウォールでこの2つへの通信を許可してください。

`br_id` と `br_pwd` が見本のままでも導入はできます。MQTT までは動き、電力の取得だけが止まった状態になります。
本物の値が届いたら、`config.json` だけ書き換えた USB メモリでもう一度起動してください。

## インストーラの動き

### どの状態からでも同じ完成状態にする

| 実行前の状態 | 動き |
|---|---|
| 純正のまま | 純正ファイルを退避してから導入する |
| 上流版が入っている | 無効化された純正 rc から `disabled` を除いて退避し、ブリッジを差し替える |
| 他のフォーク版が入っている | 各フォークの退避(nekomami-create の `stock_*`、hals5412 の `cubej1-backup/`)があれば、それを純正として使う |
| この版をもう一度実行 | 内容が同じファイルは書き換えない。変わったものだけ書き換え、関係するサービスだけ再起動する |
| Web UI で設定を変えた後、同じ USB で起動 | Cube の設定を残す(USB の `config.json` が前回と同じため) |
| 前回が途中で止まった | 書きかけの一時ファイルを消し、足りないファイルを入れ直す |
| `gndctrl` が無効にされている・rc がない | 必ず有効に戻す(Wi-Fi、USB 自動実行、リセットボタンを担っているため) |
| 工場出荷リセットの後 | 純正のままと同じ |
| 見本の値のまま | Bルートが見本で、すでに本物入りの config.json が入っていればそちらを残す。Wi-Fi が見本なら今の設定を残す |
| USB の config.json が壊れている(導入済みの config.json が有効) | 導入済みの config.json を使って続ける(黄) |
| USB の config.json が壊れている(導入済みがない、またはそれも壊れている) | `/system` には何も書かずに失敗(赤)で終わる |

### 主な処理

1. **設定の事前チェック**:JSON の形式、ホスト名、Bルートの桁数と見本値、見本の `mqtt_host`、空の `ntp_server`、Wi-Fi の SSID とパスワードを確かめる。
2. **純正ファイルの退避**:`/data/local/cubej1-fixed/stock/` に一度だけ保存し、あとから上書きしない。
3. **Wi-Fi**:USB から起動するたびに USB の設定を書き込み(内容が同じならファイルはそのまま)、`wpa_cli reconfigure` で読み込み直す。`wpa_cli` が止まったままになることがあるため、15秒で打ち切る。見本・不正な設定は書かない。読み込み直すときに、Wi-Fi が一瞬切れることがある。
4. **プログラムの配置**:`/data/local/` に置き、書き込み後に読み直して確かめる。`config.json` は 600 にする。
5. **`/system` の変更**:書き込み可能にしてから、最後に必ず読み取り専用に戻す。
   - 純正の Wi-SUN、クラウド系、tlsdated の各サービスを無効にする。退避した純正 rc から作るので、ファームの違いにも合う。`on property:` で再起動される指定も止める。
   - 他のフォークのサービスのうち、競合するもの(`/dev/ttyS1` を使う、Cube を再起動する、P2P を止める、8080 番を使う kotarou2211 の `config_web`)は止めて、`foreign/` に移す。
   - init は誰でも書き込める rc を読み込まないため、rc の権限を 644 にそろえる。
   - ペアリング用 AP(`CubeJ-xxxxxx`)側の待ち受けポートを、IPv4 と IPv6 の両方で塞ぐ。
6. **adb**:`adb_mode` のとおりに設定する。変更があったときだけ adbd を再起動する。
7. **サービスの起動**:rc は起動時にしか読み込まれないため、初回は直接起動し、次の起動からは init が引き継ぐ。二重起動は、ブリッジと cube_guard のそれぞれが防ぐ(2つ目は1つ目が終わるまで待つ)。
8. **導入後の確認**:プロセス、権限、ファイアウォールの規則数、MQTT ブローカーへの接続、NTP の応答を確かめ、結果を記録する。

## アンインストール(純正に戻す)

`production_tool/` に `UNINSTALL` という名前の空ファイルを置き、その USB メモリで起動します(終わるとシアンに点滅)。

- 退避しておいた純正の rc、ファイアウォール設定、スクリプトを書き戻し、この版のサービスとファイル(`mqtt_bridge.py`、`cube_guard.py`、`web_ui.py`、`config.json`、`config.json.bak`、`led_effect.sh`)を消します。導入前になかった rc(予備の rc を置いたもの)は消します。
- adb の設定(`persist.adb.tcp.port`、`persist.sys.usb.config`)を導入前の値に戻します。ただし、その起動中は adb がつながったままです。導入前の `persist.adb.tcp.port` が空だった場合は `-1`(無効)にします。導入前の `persist.sys.usb.config` が空だった場合は、そのままにします。
- タイムゾーン(`persist.sys.timezone`)を導入前の値に戻します。導入前に設定がなかった場合は `GMT` にします(設定なしと同じ扱い)。
- Wi-Fi 設定、ログ、純正の退避は残します(再導入に使うため)。
- **再起動すると純正の状態に戻ります。** 他のフォークのサービスで `foreign/` に移したものは、自動では戻しません。

## このツールが常駐させるもの

| サービス | プログラム | 役目 |
|---|---|---|
| `mqtt_ha_bridge` | `mqtt_bridge.py` | Wi-SUN でメーターから値を取り、MQTT で送る |
| `cubej_guard` | `cube_guard.py` | NTP で時計を合わせる(起動時と1時間ごと)。adbd が応答しなくなったら再起動する |
| `cubej_webui` | `web_ui.py` | ログの参照と設定の変更をする Web UI |

ログ(英語):`/data/local/mqtt_bridge.log`、`/data/local/cube_guard.log`、`/data/local/web_ui.log`、`/data/local/cubej1-fixed/install.log`

### Web UI

ブラウザで `http://<CubeのIP>:8080/` を開き、`webui_user` / `webui_password` でログインします。
`webui_password` を設定しないと起動しません(導入時に黄の警告が出ます)。

- **ログ**:`mqtt_bridge.log`、`cube_guard.log`、`install.log`、`web_ui.log` を見られます。
  末尾100行・500行・全部の切り替え、ひとつ前のログ(`.1`)、10秒ごとの自動更新、ダウンロードができます。ログの文言は英語です。
- **設定**:`config.json` のすべての項目を変えられます。秘密の値(Bルートのパスワード、MQTT と Web UI のパスワード)もそのまま表示します。
  - 保存前に入力をチェックし、誤りがあれば保存しません。Bルートが見本の値のままなら、保存したうえで注意を出します。
  - 保存すると前の設定を `config.json.bak` に残し、変わった項目に関係するサービスだけを再起動します。
  - `adb_mode` を変えると adbd を再起動します(つながっている adb は切れます)。
  - Web UI のユーザー名・パスワード・ポートを変えると、Web UI 自身が再起動します。新しい値で開き直してください。
  - Wi-Fi の設定は変えられません(誤ると Cube に届かなくなるため)。USB の `wpa_supplicant.conf` で変えてください。
- **安全のための仕組み**
  - ログインに5回続けて失敗すると、その端末からは最後の失敗から5分間受け付けません。
  - 保存はページに埋め込んだトークンで確かめます(ほかのサイトからの偽の送信を防ぐため)。
  - ペアリング用 AP(`CubeJ-xxxxxx`)側からは使えません。インストーラのファイアウォール設定に加えて、Web UI も起動時と10分ごとに自分のポートを p2p 側で塞ぐ規則(IPv4/IPv6)を確かめて足します(画面でポートを変えた場合や、起動時に純正スクリプトが規則を消した場合のため)。さらに `192.168.100.x` からの接続は Web UI 自身も拒否します。
  - 通信は暗号化されない HTTP です。パスワードと秘密の値が LAN に平文で流れるので、信頼できる LAN だけで使ってください。

### タイムゾーン(JST 固定)

ログの時刻は日本時間(JST、+09:00)で書きます。変更はできません。

- 3つのプログラムは、起動時に自分のタイムゾーンを `JST-9` にします(Cube にタイムゾーンのデータがなくても効き、再起動を待たずに反映されます)。
- インストーラは Cube 本体のタイムゾーン設定 `persist.sys.timezone` を `Asia/Tokyo` にします。インストーラ自身のログ(`install.log`、`cubej1_result.txt`)も日本時間です。
- 時刻合わせ(NTP)には影響しません。内部の時刻は UTC のまま合わせます。
- この版を入れた直後は、ログの途中で時刻が UTC から JST に変わる(9時間進む)ことがあります。

### 時刻合わせ(NTP)

純正の tlsdated は、終了した NextDrive のサーバーを参照しているため、時計が合いません。
この版は tlsdated を止め、`ntp_server` で指定したサーバーに NTP(UDP 123)で問い合わせて時計を合わせます。`ntp_server` が空なら時刻合わせはしません(導入時に警告が出ます)。

- 応答がない、または応答の内容が正しくないときは、時計をそのままにしてログに書き、5分後にもう一度問い合わせます。ほかのサーバーには切り替えません。
- ルーターの NTP サーバー機能が有効になっているかは、導入後に `cubej1_result.txt` の「NTP ... answers」の行で確かめてください。

### adb の自動復旧

Cube の adbd は TCP の接続を1本しか受け付けず、PC 側に古い接続が残ると応答しなくなります。
`cube_guard` は10分ごとに adbd が応答するかを確かめ、3回続けて(30分)応答がなければ adbd だけを再起動します(30分に1回まで)。
同じ adb 接続を30分以上使い続けると、この再起動で切れることがあります。

## 上流からの変更点

| 問題 | 対応 | 出典 |
|---|---|---|
| Wi-SUN が切れても再接続しない(タイムアウトが例外にならない) | 応答なしが続く、または EVENT 24/29 で接続し直す(5〜300秒のバックオフ)。前回の PAN を使って、スキャンを省いて接続する | レビュー、enkunkun、hals5412、ryuya0124 |
| SKSCAN の待ち時間が短い(duration を秒と取り違えている) | 実際の走査時間 0.01×(2^n+1)×32 秒+10 秒待つ。duration は8まで。途中で打ち切られた結果は使わない | nekomami-create、hals5412、kotarou2211 |
| 別の家のメーターにつながることがある | スキャン結果の PairID が Bルート ID の末尾8桁と一致する PAN だけを使う | ryuya0124、hals5412 |
| 応答を照合していない | TID、送信元(0x028801)、ESV で照合する。通知(0x73)や遅れて届いた応答は読み飛ばす | レビュー、nekomami-create、hals5412 |
| E8 の 0x7FFE などを値として送る | 「データなし」や範囲外の値は送らない | レビュー |
| 単位が分かる前に積算値を送る | E1 を受け取るまで送らない | hals5412、enkunkun |
| E7 のない応答も成功扱い | E7 がない応答は失敗として数える | kotarou2211 |
| SKSETPWD/SKSETRBID の失敗に気づかない | OK/FAIL を確かめ、認証情報の誤りとしてログに書く | レビュー |
| WOPT を毎回書いてフラッシュを消耗する | ROPT で確かめ、必要なときだけ書く | enkunkun、hals5412 |
| ブローカーが止まると全体が止まる | MQTT の再接続は止まらずに続け、計測も続ける。送れない値は100件・5分まで溜め、古い値は捨てる | レビュー |
| keepalive が 60 秒固定で、ping が取得間隔に左右される | ping を別スレッドで送る(既定 120 秒) | レビュー |
| HA でブリッジの停止が分からない | LWT と availability を使い、ディスカバリーは再接続のたびに送り直す | hals5412 |
| LED を消えたままにする、純正の表示を隠す | LED に触れない | nekomami-create |
| ログが際限なく増える | サイズ上限で回す。計測値のログは10分に1回 | レビュー、hals5412 |
| 想定外の例外で黙って止まる | 例外の内容をログに残す | enkunkun、hals5412 |
| 初回導入ですぐに起動しない(rc は起動時にしか読み込まれない) | 初回は直接起動する | レビュー、nekomami-create |
| rc の権限が 0666 だと init が読み込まない | 644 にそろえる | nekomami-create |
| 純正を退避せず上書きする。ro に戻さない | 一度だけ退避し、必ず ro に戻す。アンインストールを用意 | レビュー、nekomami-create、hals5412 |
| ペアリング用 AP から adb の root に入れる | p2p 側のポートを IPv4/IPv6 とも塞ぐ(`gndctrl` は止めない) | nekomami-create |
| 終了したクラウドに接続し続け、DNS 問い合わせが大量に出る | クラウド系の sessiond・fms・fmssecman・NDCloudDaemon・rds・iijschedule・transman を無効にする(Wi-SUN 系の wisund・NDEcLiteAgent と tlsdated も無効にする) | hals5412、toufune、enkunkun |
| 時計が合わない | NTP(`ntp_server` で指定)で合わせる | hals5412(問題の指摘) |
| adbd が応答しなくなる | 自動で再起動する | hals5412、enkunkun |
| config.json が 644 | 600 にする | nekomami-create、hals5412 |

ペアリング用 AP は、P2P 自体を止める方法(hals5412)ではなく、ファイアウォールで塞ぐ方法(nekomami-create)を選びました。
P2P を止めると Wi-Fi 側に影響が出ることがあり、`gndctrl` を止めると復旧できなくなるためです。
AP の電波そのものは出続けます。

## 安全上の注意

- `adb_mode` が `persistent`(既定)のときは、LAN 内の誰でも認証なしで root シェルに入れます。Wi-Fi のパスワードや Bルートの認証情報も読めます。信頼できる LAN でだけ使うか、`boot` か `off` にしてください。
- `off` にすると、ネットワーク経由の adb は使えなくなります。設定を戻すには、USB メモリでもう一度導入します。
- MQTT と Web UI は平文(TLS なし)です。Web UI には秘密の値がそのまま表示されます。
- Cube のファームウェアの更新はもう来ません。

## 困ったとき

```sh
adb connect <CubeのIP>:5555
adb shell cat /data/local/cubej1-fixed/install.log
adb shell tail -50 /data/local/mqtt_bridge.log
adb shell tail -20 /data/local/cube_guard.log
adb disconnect          # adb は同時に1接続だけ。終わったら切る
```

- **`no PAN of our meter found` が続くとき**:ブリッジを止め(`adb shell stop mqtt_ha_bridge`)、`/dev/ttyS1` を 115200 8N1 で開いて、手でスキャンします。`SKSETPWD C <パスワード>`、`SKSETRBID <ID>`、`SKSCAN 2 FFFFFFFF 6 0` を送り、60秒以上待ってください(手順は nekomami-create/cubeJ1 の README が詳しいです)。
  - `EPANDESC` が返り、PairID が ID の末尾8桁と一致すれば、電波は届いています。
  - `SKSETPWD` や `SKSETRBID` が `FAIL` なら、認証情報が間違っています。
- **`found N PAN(s) but none with our Pairing ID`**:近所のメーターしか見えていません。Bルート ID を確かめてください。
- **IPv4 で Cube が見つからないとき**:IPv6 のリンクローカルアドレス(MAC から計算できます)で adb に入れることがあります。

## 検証

| 検証 | 内容 | 結果 |
|---|---|---|
| Python 2.7 の構文 | 3つの .py を Python 2.7 の文法で解析 | 合格 |
| 単体テスト(`tests/test_bridge.py`) | ECHONET の解析・照合・0x7FFE、PairID の選択、スキャン時間、MQTT のパケットと keepalive とキュー、NTP の検証、adb の確認、cube_guard の二重起動防止、JST での時刻、インストーラ補助 | 34件 合格 |
| 結合テスト(`tests/test_bridge_e2e.py`) | 擬似端末で Wi-SUN モジュールを模擬:接続、通知の読み飛ばし、送信、メーターの無応答、再接続 | 合格 |
| Web UI(`tests/test_web_ui.py`) | ログイン、失敗時の制限(最後の失敗から5分)、ログ表示(エスケープ・行数・ダウンロード)、設定の表示と入力チェック、見本値の注意、保存(`.bak`・権限 600)、関係するサービスだけの再起動、トークン、ポートの補正、ファイアウォール規則の追加、空の NTP サーバー、実際のプロセスでの起動と再起動 | 26件 合格 |
| インストーラ(`tests/test_installer.py`) | 模擬 Cube で25の状態を mksh・busybox sh・dash で実行 | 75件 合格 |
| shellcheck | `production_tool` | 指摘なし |

**確かめられていないこと**(実機で確認してください)

- **Python 2.7 での実行**:この環境には Python 2.7 の実行環境がないため、実行テストは Python 3 だけです。コードは両方で動くように書いています。
- **Android の init、toybox/toolbox のコマンド、`iptables_firewall.sh` の実物との組み合わせ**:テストではスタブで代用しています。
- **初回導入時に直接起動したプロセスが、USB 自動実行の終了後も残るか**:残らなかった場合でも、次の起動からは init が起動します。
- **ペアリング用 AP のアドレス帯**:Web UI が拒否する `192.168.100.x` は、nekomami-create/cubeJ1 の記録をもとにした仮定です。
- **時計の書き換え**:`settimeofday`(ctypes)を試し、だめなら `date` を試す方法で、どちらが Cube で通るか。

```sh
python3 -m unittest discover -s tests -v
```

## ファイル構成

```text
CubeJMTS.txt                  空ファイル(USB 自動実行の目印)
production_tool/
├── production_tool           インストーラ/アンインストーラ
├── install_helper.py         インストーラ用の補助(設定チェック、rc 生成、ファイアウォール、確認)
├── mqtt_bridge.py            Wi-SUN ↔ ECHONET Lite ↔ MQTT ブリッジ
├── cube_guard.py             NTP 時刻合わせと adb 監視
├── web_ui.py                 Web UI(ログ参照と設定変更)
├── mqtt_ha_bridge.rc         ブリッジの init 定義
├── cubej_guard.rc            cube_guard の init 定義
├── cubej_webui.rc            Web UI の init 定義
├── wisund_disabled.rc        純正 rc が見つからないときの予備
├── ndeclite_disabled.rc      同上
├── led_effect.sh             LED 制御(上流のまま)
├── config.json               設定(要編集)
└── wpa_supplicant.conf       Wi-Fi 設定(USB から起動するたびに Cube へ反映)
tests/                        テスト(USB にはコピー不要)
```

## クレジット

- 元プロジェクト:[tsuyopon123/cube-j1-mqtt](https://github.com/tsuyopon123/cube-j1-mqtt)(MIT)。root 化の仕組みは [Zenn の記事](https://zenn.dev/tsuyopon123/articles/cube-j1-root)
- 実機での知見を参考にしたフォーク:
  [nekomami-create/cubeJ1](https://github.com/nekomami-create/cubeJ1)、
  [hals5412/cube-j1-mqtt](https://github.com/hals5412/cube-j1-mqtt)、
  [enkunkun/cube-j1-mqtt](https://github.com/enkunkun/cube-j1-mqtt)、
  [ryuya0124/cube-j1-mqtt](https://github.com/ryuya0124/cube-j1-mqtt)、
  [kotarou2211/cube-j1-mqtt-webui](https://github.com/kotarou2211/cube-j1-mqtt-webui)、
  [toufune/cube-j1-mqtt](https://github.com/toufune/cube-j1-mqtt)、
  [rain714/cube-j1-echonetlite](https://github.com/rain714/cube-j1-echonetlite)
