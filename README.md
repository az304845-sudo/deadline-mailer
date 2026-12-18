# deadline-mailer

WebClass の「課題実施状況一覧」から未実施の課題を読み、締切順にまとめて自分の Gmail に送る（読むだけ。提出や設定変更はしない）。

- 動かす場所：GitHub Actions（`.github/workflows/mailer.yml`）。手動起動（workflow_dispatch）だけ
- 起こす係：Google Apps Script（`gas/kick.js`）が 8:00 / 13:00 / 20:00 JST に起こす（Actions の schedule は遅れるので使わない）
- 学校の URL・ID・パスワード・送り先・科目名は **Secrets にだけ**置く。公開リポジトリなのでコードとログには出さない

## Secrets（Settings → Secrets and variables → Actions）

| 名前 | 中身 |
|---|---|
| PORTAL_BASE | ポータルの `https://ホスト名` |
| LMS_HOST / IDP_HOST | WebClass・統合認証のホスト名 |
| LOGIN_ID / LOGIN_PASSWORD | 統合認証の ID・パスワード |
| GMAIL_ADDRESS / GMAIL_APP_PASSWORD | 送る Gmail とアプリパスワード |
| MAIL_TO | 送り先 |
| MAIL_PREFIX | 件名の【】の中 |
| EXCLUDE_COURSES | 外す科目（カンマ区切り。任意） |

一時的な失敗（ネット・統合認証サーバーの 500）は2分後・5分後にやり直し、それでも駄目なら「【…】取得失敗」が届く。
