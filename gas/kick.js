/**
 * GitHub Actions（az304845-sudo/deadline-mailer の mailer.yml）を 8:00 / 13:00 / 20:00 に起こす。
 * Actions の schedule は大きく遅れる・飛ぶので、こちらが5分ごとに時刻を見て、その回をまだ起こしていなければ起こす。
 * 必要なスクリプト プロパティ：GITHUB_TOKEN（fine-grained トークン。deadline-mailer の Actions: Read and write だけ）
 * 最初に1回だけ setup() を実行する（5分ごとのトリガーを付ける）。止めるときは stop()。
 */
var REPO = 'az304845-sudo/deadline-mailer';
var WORKFLOW = 'mailer.yml';
var SLOTS = [8, 13, 20];        // 時（JST）
var WINDOW_HOURS = 3;           // その回の時刻から3時間までは起こし直す（GAS が止まっていた時の取りこぼし用）

function kick() {
  var now = new Date();
  var today = Utilities.formatDate(now, 'Asia/Tokyo', 'yyyy-MM-dd');
  var hour = Number(Utilities.formatDate(now, 'Asia/Tokyo', 'H'));
  var props = PropertiesService.getScriptProperties();
  SLOTS.forEach(function (slot) {
    if (hour < slot || hour >= slot + WINDOW_HOURS) return;
    var key = 'KICKED_' + today + '_' + slot;
    if (props.getProperty(key)) return;
    if (dispatch_(false)) {
      props.setProperty(key, now.toISOString());
      console.log('起こしました ' + key);
    }
  });
  cleanup_(props, today);
}

/** 動作確認用：今すぐ1回起こす（dry=true なら送らずに件名だけ）。 */
function kickNowDry() { return dispatch_(true) ? '起こしました（dry）' : '失敗（ログを見て）'; }
function kickNow() { return dispatch_(false) ? '起こしました' : '失敗（ログを見て）'; }

function dispatch_(dry) {
  var token = PropertiesService.getScriptProperties().getProperty('GITHUB_TOKEN');
  if (!token) throw new Error('スクリプト プロパティ GITHUB_TOKEN がありません');
  var res = UrlFetchApp.fetch(
    'https://api.github.com/repos/' + REPO + '/actions/workflows/' + WORKFLOW + '/dispatches',
    {
      method: 'post',
      contentType: 'application/json',
      headers: { Authorization: 'Bearer ' + token, Accept: 'application/vnd.github+json' },
      payload: JSON.stringify({ ref: 'main', inputs: { dry: dry ? 'true' : 'false' } }),
      muteHttpExceptions: true
    });
  if (res.getResponseCode() === 204) return true;
  console.error('GitHub が受け付けませんでした（HTTP ' + res.getResponseCode() + '）。5分後にもう一度試します');
  return false;
}

function cleanup_(props, today) {
  var all = props.getProperties();
  Object.keys(all).forEach(function (k) {
    if (k.indexOf('KICKED_') === 0 && k.slice(7, 17) < today) props.deleteProperty(k);
  });
}

function setup() {
  stop();
  ScriptApp.newTrigger('kick').timeBased().everyMinutes(5).create();
  return '5分ごとのトリガーを付けました（8:00 / 13:00 / 20:00 に Actions を起こします）';
}

function stop() {
  ScriptApp.getProjectTriggers().forEach(function (t) {
    if (t.getHandlerFunction() === 'kick') ScriptApp.deleteTrigger(t);
  });
}
