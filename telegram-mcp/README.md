# Telegram MCP サーバー（ローカル stdio / Bot API）

Telegram のメッセージを Claude Code から読むための MCP サーバーです。
標準ライブラリだけで動くので、インストール作業はありません（Python 3.9+）。

## 何が読めて、何が読めないか

このサーバーは **Bot API** を使います。個人アカウントの全チャットを読む
MTProto 方式ではないので、範囲は次のとおりです。

読める:

- ボットを追加したグループ／チャンネルに、**追加後に**投稿されたメッセージ
- ボットに直接送った DM

読めない:

- ボットが参加していないチャット
- あなた個人の DM や既存の会話
- **ボットが参加する前の過去ログ**（Bot API に履歴取得の口がありません）

このため、`fetch_updates` が受け取ったメッセージをローカルの JSONL に
蓄積し、`read_messages` / `search_messages` はその蓄積を検索します。
Telegram は同じ更新を一度しか配信しないので、**`fetch_updates` を回した
ぶんだけ履歴が育つ**という作りです。

保存先は既定で `~/.telegram-mcp/`（`messages.jsonl` と `offset`）。
`TELEGRAM_MCP_DATA_DIR` で変更できます。

## セットアップ

1. **ボットを作る** — Telegram で [@BotFather](https://t.me/BotFather) に
   `/newbot` を送り、指示に従います。最後にトークン
   （`123456789:AA...` 形式）が渡されます。

2. **グループの全メッセージを読めるようにする**（グループで使う場合のみ）—
   既定ではボットは自分宛のメンションとコマンドしか受け取りません。
   BotFather に `/setprivacy` → ボットを選択 → **Disable** を送ります。

3. **ボットをチャットに追加する** — 読みたいグループ／チャンネルに招待します。
   チャンネルの場合は管理者にする必要があります。

4. **トークンを環境変数に置く** — シェルの設定ファイル（`~/.zshrc` など）に:

   ```sh
   export TELEGRAM_BOT_TOKEN='123456789:AA...'
   ```

   リポジトリ直下の `.mcp.json` がこの変数を読みます。トークンを
   `.mcp.json` に直接書かないでください（コミットされます）。

5. **Claude Code を起動する** — このリポジトリで `claude` を起動すると
   `.mcp.json` を検出して承認を尋ねてきます。`/mcp` で `telegram` が
   connected になっていることを確認してください。

6. **疎通確認** — Claude に「get_me を実行して」と頼みます。
   ボット名と `can_read_all_group_messages=True`（手順 2 を実施した場合）が
   返れば成功です。

## ツール

| ツール | 用途 |
|---|---|
| `get_me` | 接続確認。ボットの権限と蓄積件数を表示 |
| `fetch_updates` | Telegram から新着を取得してローカルに保存。`wait_seconds` で最大50秒のロングポーリング |
| `list_chats` | 蓄積済みのチャット一覧（件数・最終受信時刻つき） |
| `read_messages` | 蓄積を読む。`chat`（IDまたはタイトルの一部）、`since` / `until`、`limit` で絞り込み |
| `search_messages` | 本文検索。大文字小文字を無視、`regex: true` で正規表現 |
| `get_chat` | チャットの現在情報（タイトル・種別・人数・説明）を Telegram から直接取得 |

すべて読み取り専用です。このサーバーからメッセージを送信することはできません。

写真・動画・スタンプなどは `[photo] キャプション` のようなラベルとして
保存されます（ファイル本体はダウンロードしません）。

## 注意点

- **`getUpdates` は webhook と排他です。** 同じボットに webhook を
  設定していると `fetch_updates` は失敗します。`deleteWebhook` を呼ぶか、
  別のボットを使ってください。
- **更新の配信は一度きりです。** 別のプロセス（別の `getUpdates`
  ポーリング）が同じボットで動いていると、メッセージを取り合って
  どちらも歯抜けになります。同時に1つだけ動かしてください。
- **未取得の更新は約24時間で Telegram 側から消えます。** 継続的に
  ログを残したい場合は、定期的に `fetch_updates` を回す必要があります。
- `messages.jsonl` は平文です。保存先ディレクトリの権限に注意してください。

## テスト

```sh
python3 -m unittest discover -s telegram-mcp/tests
```

Telegram API へは接続しません（スタブ化しています）。プロトコル層の
テストはサーバーを実際にサブプロセスとして起動し、stdio 越しに
JSON-RPC を往復させています。
