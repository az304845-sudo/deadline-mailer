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

## Google Classroom の課題も混ぜる
送り先の Gmail に届く Classroom の通知メール（no-reply@classroom.google.com）を IMAP で読む（既読にはしない）。
GMAIL_APP_PASSWORD をそのまま使うので、追加の Secrets は要らない。
- 課題はリンクの `/c/<授業>/a/<課題>/` で見分け、「成績」「返却」のメールが来ていれば済んだものとして外す
- 締切は本文の「締切：12月19日（土）17:00」を優先し、無ければ「期限 12月19日」（時刻なしは 23:59）
- 課題がフォーム（forms.gle など）なら、Classroom 側で提出が分からないので「出したかは分からない」と添える
- Classroom が読めなくても、WebClass の分はそのまま送る（本文の末尾に読めなかったと一行出る）

## 提出したかどうかの判定（2026-12-20〜）
- 課題実施状況一覧の「解答あり」は、レポートを開いただけでも付く。各授業の「マイレポート」に提出日が無いレポートは未提出に戻し、「（開いた記録だけあり。未提出）」と添える
- 締切の設定が無い未提出（作られて150日以内）は「締切の設定が無い未提出」に出す
- 授業トップ（お知らせ・資料）に期末試験／定期試験の話があれば「試験の予定」に出す（教職の科目は外す）
- テスト（試験）形式はマイレポートに出ないので、開いただけの判別はできない
