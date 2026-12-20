#!/usr/local/bin/python3
"""WebClass の「課題実施状況一覧」から未実施の課題を読み、Gmail に届いた Google Classroom の課題通知も混ぜて、締切順にまとめて Gmail に送る（GitHub Actions 版）。読むだけ（提出・設定変更・メッセージを開くことはしない）。

  python mailer.py         取得してメールを送る（GitHub Actions から。起こすのは外の GAS）
  python mailer.py --dry   送らずに件名だけ出す（中身は公開ログに出さない）

学校の URL・ID・パスワード・送り先・外す科目は GitHub の Secrets にだけ置く。このファイルには書かない。
"""
import argparse
import json
import re
import smtplib
import subprocess
import sys
import traceback
from datetime import datetime, timedelta, timezone
from email.header import Header
from email.mime.text import MIMEText
from email.utils import formatdate
from pathlib import Path

import os

def env(name, required=True):
    v = os.environ.get(name, "").strip()
    if required and not v:
        raise SystemExit(f"環境変数 {name} がありません（GitHub の Secrets に登録）")
    return v

# 学校の URL・アカウント・送り先・外す科目は、公開リポジトリに書かないよう全部 Secrets から読む
PORTAL_BASE = env("PORTAL_BASE").rstrip("/")          # 例 https://<portal-host>
LMS_HOST = env("LMS_HOST")                             # 例 <lms-host>（ホスト名だけ）
IDP_HOST = env("IDP_HOST")                             # 例 <idp-host>（ホスト名だけ）
CONFIG = {"to": env("MAIL_TO"),
          "exclude_courses": [x.strip() for x in env("EXCLUDE_COURSES", False).split(",") if x.strip()]}
STATE = Path(os.environ.get("RUNNER_TEMP", "/tmp")) / "deadline-mailer"
PROFILE = STATE / "browser"
LOG = STATE / "run.log"                                # Actions のログ（公開）には中身を出さない
PREFIX = env("MAIL_PREFIX", False) or "締切"
# 出さない課題（Secrets の IGNORE_TASKS に「科目|課題名」をカンマ区切り。どちらも部分一致）
IGNORE = [tuple(x.split("|", 1)) for x in (env("IGNORE_TASKS", False) or "").split(",") if "|" in x]


def ignored(course, name):
    return any(c.strip() in course and n.strip() in name for c, n in IGNORE)         # 件名の【】の中（Mac 版と同じ件名にするため Secrets で）
JST = timezone(timedelta(hours=9))

PORTAL_LOGIN = PORTAL_BASE + "/portal/login/login.php?next="
PORTAL_HOME = PORTAL_BASE + "/portal/"
WEBCLASS_SSO = PORTAL_BASE + "/portal/sso/Parm.php?auth_mode=1&group_id="
PORTAL_HOST = PORTAL_BASE.split("//", 1)[1]
API = "/webclass/ip_mods.php/plugin/score_summary_table/"
WEEK = "月火水木金土日"


class Fail(Exception):
    """取得失敗として1行でメールする理由。"""


class Transient(Fail):
    """ネット切れ・大学側のサーバーエラーなど、時間をおけば通る失敗。やり直しの対象。"""


def online(host=None):
    host = host or PORTAL_HOST
    import socket
    try:
        socket.create_connection((host, 443), timeout=10).close()
        return True
    except OSError:
        return False


def wait_online(max_wait=900):
    """スリープ明けやテザリング切れで、ネットが戻るまで最大15分待つ。"""
    import time
    end = time.time() + max_wait
    while not online():
        if time.time() > end:
            return False
        time.sleep(30)
    return True


def check_page(page):
    """ネットのエラー画面・統合認証サーバーのエラー画面なら Transient にする。"""
    if page.url.startswith("chrome-error://"):
        raise Transient("ネットにつながっていなかった（Chrome の接続エラー画面）")
    body = text_of(page)
    if "HTTP Status 5" in body or "Unable to do Single Sign On" in body or "Internal Server Error" in body:
        raise Transient("大学の統合認証サーバーがエラーを返した（HTTP 500。大学側の一時的な不調）")


def snapshot(page, why):
    """止まった画面を後から見られるように残す（URL はパスまで・入力欄の中身は書かない）。"""
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(STATE / "last_fail.png"))
        url = page.url.split("?")[0].split("#")[0]
        hashpart = page.url.split("#")[1].split("&")[0] if "#" in page.url else ""
        body = " ".join(text_of(page).split())[:400]
        log(f"止まった画面（{why}）：{url} #{hashpart}｜{body}")
    except Exception as e:
        log(f"止まった画面を残せなかった：{type(e).__name__}")


def log(msg):
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a") as f:
        f.write(f"{datetime.now(JST):%Y-%m-%d %H:%M:%S} {msg}\n")


# ---------- 秘密（Secrets → 環境変数） ----------
def keychain(service):
    """Mac 版の keychain() の代わり。(アカウント, パスワード) を環境変数から。"""
    if service == "school":
        return env("LOGIN_ID"), env("LOGIN_PASSWORD")
    return env("GMAIL_ADDRESS"), env("GMAIL_APP_PASSWORD")


# ---------- ブラウザ ----------
def text_of(page):
    try:
        return page.inner_text("body", timeout=5000)
    except Exception:
        return ""


def consent_if_any(page):
    """学籍番号などの属性送信の同意画面が出ていたら同意して進む（依頼どおり）。出ていなければ何もしない。"""
    body = text_of(page)
    if "/consent" not in page.url and not any(w in body for w in ("同意", "送信される情報", "属性", "Consent", "Released Information", "agree")):
        return False
    for label in ("同意する", "同意して送信", "同意", "Accept", "承認"):
        btn = page.locator(f"input[type=submit][value*='{label}'], button:has-text('{label}')")
        if btn.count():
            btn.first.click()
            page.wait_for_load_state("networkidle", timeout=60000)
            log(f"同意画面で「{label}」を押した")
            return True
    return False


def login_if_needed(page, headed):
    try:
        page.goto(PORTAL_LOGIN, wait_until="networkidle", timeout=90000)
    except Exception as e:
        if "ERR_INTERNET_DISCONNECTED" in str(e) or "ERR_NAME_NOT_RESOLVED" in str(e) or "Timeout" in type(e).__name__:
            raise Transient(f"ポータルを開けなかった（ネット切れ・応答なし：{type(e).__name__}）")
        raise
    for _ in range(4):
        check_page(page)
        consent_if_any(page)
        if PORTAL_HOST + "/portal/u" in page.url or LMS_HOST in page.url:
            return
        if IDP_HOST not in page.url:
            page.wait_for_load_state("networkidle", timeout=60000)
            continue
        if headed:
            # 本人が画面でログインする（多要素認証もここで通す）。ポータルに着くまで最大5分待つ
            print("開いた画面で統合認証にログインしてください（多要素認証もここで）。ポータルが出たら自動で進みます。")
            page.wait_for_url("**/portal/u*", timeout=300000)
            return
        user = page.locator("#idToken1")
        if not user.count():
            page.wait_for_timeout(3000)
            if not page.locator("#idToken1").count():
                raise Fail("統合認証の画面の形が変わった（ID の欄が見つからない）")
        account, password = keychain("school")
        page.fill("#idToken1", account)
        page.fill("#idToken2", password)
        password = None
        page.click("#idToken3_0")   # 「パスワードでログイン」
        # パスワードのあと、属性送信の同意画面（idp の /saml2/consent/、英語で Accept / Reject）が出ることがある → 同意して進む
        for _ in range(60):
            page.wait_for_timeout(1000)
            if IDP_HOST not in page.url:
                break
            if "/consent" in page.url:
                consent_if_any(page)
            check_page(page)
        else:
            body = text_of(page)
            snapshot(page, "統合認証の後")
            if "正しくありません" in body or "失敗" in body:
                raise Fail("統合認証の ID かパスワードが違うと言われた（Secrets の LOGIN_ID / LOGIN_PASSWORD を登録し直して）")
            if any(w in body for w in ("認証コード", "ワンタイム", "Authenticator", "多要素", "確認コード", "OTP")):
                raise Fail("多要素認証を求められた。クラウドでは通せない。Mac 版で --login してから考える")
            raise Fail("統合認証から先に進めない（画面が想定と違う）")
        page.wait_for_load_state("networkidle", timeout=60000)
    if "portal/u" not in page.url and LMS_HOST not in page.url:
        snapshot(page, "ポータルの前")
        check_page(page)
        raise Fail("ポータルに入れなかった（同意画面などで止まった可能性）")


def fetch_tasks(headed=False):
    from playwright.sync_api import sync_playwright
    PROFILE.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(str(PROFILE), headless=not headed, locale="ja-JP",
                                                   timezone_id="Asia/Tokyo")
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            login_if_needed(page, headed)
            page.goto(WEBCLASS_SSO, wait_until="networkidle", timeout=90000)
            check_page(page)
            consent_if_any(page)
            if LMS_HOST + "/webclass" not in page.url:
                page.wait_for_url(f"**{LMS_HOST}/webclass/**", timeout=60000)
            # 「課題実施状況一覧」の画面と同じ JSON を読む（GET だけ）
            data = page.evaluate("""async (api) => {
                const get = async (u) => { const r = await fetch(u, {credentials: 'include'});
                    if (!r.ok) throw new Error(u.split('?')[0].split('/').pop() + ' HTTP ' + r.status); return r.json(); };
                const courses = await get(api + 'courses');
                const out = [];
                for (const c of courses) {
                    const items = await get(api + 'contents?group_id=' + encodeURIComponent(c.group_id));
                    for (const x of items) out.push({course: c.group_name, name: x.contents_name, start: x.start_date,
                        end: x.end_date, created: x.created_at,
                        done: (x.scores || []).some(s => s.answer_datetime)});
                }
                return {courses: courses.length, items: out};
            }""", API)
            if data.get("courses"):
                try:
                    read_courses(page, data["items"])
                except Exception as e:      # 授業ページが読めなくても、今までどおりの判定で送る
                    log(f"授業ページを読めなかった：{type(e).__name__}: {str(e)[:120]}")
        finally:
            ctx.close()
    if not data.get("courses"):
        raise Fail("課題実施状況一覧に授業が1つも無い（ログインの状態がおかしい可能性）")
    return data["items"]


# 授業ページから拾った「試験の予定」（科目, 文）。build で末尾に出す
EXAMS = []
RE_EXAM = re.compile(r"期末試験|定期試験|期末テスト|最終試験")
RE_DATEISH = re.compile(r"\d{1,2}\s*月\s*\d{1,2}\s*日|\d{1,2}/\d{1,2}")


def exam_entry(text, now=None):
    """文や PDF の文字から（日時, 終了時刻, 詳細）を拾う。日付が無ければ None。"""
    import unicodedata
    t = re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))
    m = re.search(r"(\d{1,2})月(\d{1,2})日(?:\(.\))?(?:(\d{1,2})(?::|時)(\d{2})?分?)?(?:[-~〜–ー](\d{1,2}:\d{2}))?", t)
    if not m:
        return None
    now = now or datetime.now(JST)
    y = now.year + (1 if int(m.group(1)) < now.month - 3 else 0)
    when = datetime(y, int(m.group(1)), int(m.group(2)), int(m.group(3) or 0), int(m.group(4) or 0), tzinfo=JST)
    detail = []
    room = re.search(r"教室[:：]([A-Za-z0-9\-]+)", t)
    if room:
        detail.append(f"教室 {room.group(1)}")
    if "オンライン" in t:
        detail.append("オンライン")
    if "マークシート" in t:
        detail.append("マークシート")
    if "持ち込" in t and "手書き" in t:
        detail.append("手書きメモ持ち込み可")
    return when, (m.group(5) if m.group(5) else ("" if m.group(3) else None)), "・".join(detail)


def exam_from_material(page, title):
    """資料を開き（資料なので「開始」は見るだけ）、中の PDF から試験の日時・教室を拾って1行にする。見つからなければ None。"""
    import io
    from urllib.parse import unquote, urljoin
    from pypdf import PdfReader
    page.get_by_role("link", name=title, exact=True).first.click()
    page.wait_for_load_state("networkidle", timeout=60000)
    for fr in page.frames:
        if fr.evaluate("() => { const b = [...document.querySelectorAll('input,button')].find(e => (e.value || e.innerText || '').trim() === '開始');"
                       " if (b) { b.click(); return true; } return false; }"):
            break
    page.wait_for_timeout(4000)
    urls = []
    for fr in page.frames:
        urls.append(fr.url)
        try:
            urls += fr.evaluate("() => [...document.querySelectorAll('a,embed,iframe,object')].map(e => e.href || e.src || e.data || '')")
        except Exception:
            pass
    pdf = next((x for x in urls if ".pdf" in x.lower()), None)
    if not pdf:
        return None
    if "file=" in pdf:
        pdf = unquote(pdf.split("file=", 1)[1].split("&")[0])
    pdf = urljoin(page.url, pdf)
    reader = PdfReader(io.BytesIO(page.request.get(pdf).body()))
    return "".join(p.extract_text() or "" for p in reader.pages[:3])

def read_courses(page, items):
    """各授業のトップと「マイレポート」を読む（開くだけ。教材の「開始」は押さない）。
    ・レポートは、開いただけでも「解答あり」の記録が付く。マイレポートに提出日が無ければ未提出に直す
    ・お知らせ・資料に期末試験／定期試験の話があれば EXAMS に入れる"""
    top = page.url
    links = page.evaluate("() => [...new Set([...document.querySelectorAll('a')]"
                          ".filter(a => /course\\.php\\//.test(a.href)).map(a => a.href))]")
    by_course = {}
    for x in items:
        by_course.setdefault(course_name(x["course"]), []).append(x)
    for u in links[:40]:
        try:
            page.goto(u, wait_until="networkidle", timeout=60000)
            name = course_name(page.title().split(" - ")[0])
            text = page.inner_text("body")
            lines = [l.strip() for l in text.splitlines() if l.strip()]
            # レポートの教材名（教材名の次の行が「レポート…」）
            reports = {lines[i] for i in range(len(lines) - 1) if lines[i + 1].startswith("レポート")}
            # 試験の予定。日付の無い資料（「定期試験の日時について」など）は中の PDF から日時・教室を拾う
            if not excluded(name):
                got = []
                for i, l in enumerate(lines):
                    if not RE_EXAM.search(l) or "成績" in l or "例題" in l:
                        continue
                    e = None
                    if RE_DATEISH.search(l):
                        e = exam_entry(l)
                    elif len(l) <= 40 and i + 1 < len(lines) and lines[i + 1] == "資料":
                        try:
                            pdf_text = exam_from_material(page, l)
                            e = exam_entry(pdf_text) if pdf_text else None
                        except Exception as ex:
                            log(f"試験の資料を読めず：{type(ex).__name__}: {str(ex)[:80]}")
                        page.goto(u, wait_until="networkidle", timeout=60000)
                    if not e:
                        continue
                    same = next((g for g in got if g[0].date() == e[0].date()), None)
                    if same:          # 同じ日の話は1つにまとめ、詳しいほうを残す
                        if len(e[2]) > len(same[2]) or (e[1] and not same[1]):
                            got[got.index(same)] = e
                    else:
                        got.append(e)
                EXAMS.extend((w, name, d, end) for w, end, d in got)
            if not reports or name not in by_course:
                continue
            mr = page.evaluate("() => { const a = [...document.querySelectorAll('a')].find(a => /マイレポート/.test(a.innerText)); return a ? a.href : null; }")
            if not mr:
                continue
            page.goto(mr, wait_until="networkidle", timeout=60000)
            submitted = set(page.evaluate("""() => [...document.querySelectorAll('tr')]
                .filter(r => /\\d{4}-\\d{2}-\\d{2} \\d{2}:\\d{2}/.test(r.innerText))
                .map(r => (r.querySelector('td') || r).innerText.trim())"""))
            for x in by_course[name]:
                if x["done"] and x["name"].strip() in reports and x["name"].strip() not in submitted:
                    x["done"] = False
                    x["opened_only"] = True
        except Exception as e:
            log(f"授業ページ 1件読めず：{type(e).__name__}: {str(e)[:100]}")
    page.goto(top, wait_until="networkidle", timeout=60000)


# ---------- Google Classroom（個人 Gmail に届く通知メールを読む。Google には新しくログインしない） ----------
CR_FROM = "no-reply@classroom.google.com"
CR_DAYS = 150                                    # 何日前までの通知を見るか
RE_ID = re.compile(r"classroom\.google\.com/c/([A-Za-z0-9_-]+)/a/([A-Za-z0-9_-]+)")
RE_SHIME = re.compile(r"締切\s*[:：]?\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日[^\n\d]{0,8}?(\d{1,2})\s*[:：]\s*(\d{2})")
RE_KIGEN = re.compile(r"期限\s*[:：]?\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日(?:[^\n\d]{0,8}?(\d{1,2})\s*[:：]\s*(\d{2}))?")


def _decode(v):
    from email.header import decode_header, make_header
    return str(make_header(decode_header(v or "")))


def _text(m):
    html = None
    for part in m.walk():
        ct = part.get_content_type()
        if ct in ("text/plain", "text/html") and not part.get_filename():
            t = part.get_payload(decode=True).decode(part.get_content_charset() or "utf-8", "replace")
            if ct == "text/plain":
                return t
            html = html or t
    if html:
        import html as h
        return h.unescape(re.sub(r"<[^>]+>", "\n", html))
    return ""


def _when(md, sent, has_time):
    m, d = int(md[0]), int(md[1])
    hh, mm = (int(md[2]), int(md[3])) if has_time and md[2] else (23, 59)
    t = datetime(sent.year, m, d, hh, mm, tzinfo=JST)
    if t < sent - timedelta(days=60):             # 12月に来た「1月10日」は翌年
        t = t.replace(year=sent.year + 1)
    return t


def _course(body):
    lines = [l.strip() for l in body.splitlines()]
    for i, l in enumerate(lines):
        if l == "通知設定":
            for x in lines[i + 1:]:
                if x and not x.startswith("<") and not x.startswith("http"):
                    x = re.sub(r"^\d{4}\s*", "", x)
                    return re.sub(r"\s*(春|秋)?学期$", "", x).strip()
    return "Classroom"


def fetch_classroom():
    """未完了で締切のある Classroom 課題を [(締切, 科目, 題名, None)] で返す。読むだけ・既読にもしない。"""
    import email
    import imaplib
    from email.utils import parsedate_to_datetime
    account, app_password = keychain("gmail")
    app_password = "".join(app_password.split())
    M = imaplib.IMAP4_SSL("imap.gmail.com", 993, timeout=60)
    try:
        try:
            M.login(account, app_password)
        except imaplib.IMAP4.error:
            raise Fail("Gmail を読めない（アプリパスワードでの IMAP ログインに失敗）")
        boxes = [b.decode() for b in M.list()[1] if b and b"\\All" in b]
        if not boxes:
            raise Fail("Gmail の「すべてのメール」が見つからない")
        M.select('"%s"' % re.search(r'"([^"]+)"$', boxes[0]).group(1), readonly=True)
        _, data = M.search(None, "X-GM-RAW", f'"from:{CR_FROM} newer_than:{CR_DAYS}d"')
        tasks = {}
        for num in data[0].split():
            _, got = M.fetch(num, "(BODY.PEEK[])")
            m = email.message_from_bytes(got[0][1])
            body = _text(m)
            ids = RE_ID.search(body)
            if not ids:
                continue                           # お知らせなど、課題でないもの
            subject = " ".join(_decode(m["Subject"]).split())
            sent = parsedate_to_datetime(m["Date"]).astimezone(JST)
            t = tasks.setdefault(ids.groups(), {"sent": None, "due": None, "title": "", "done": False,
                                                "form": False, "course": _course(body)})
            if subject.endswith("の成績") or "採点済み" in body or "返却済み" in body or "返却された課題" in body:
                t["done"] = True
                continue
            if "forms.gle/" in body or "docs.google.com/forms" in body:
                t["form"] = True
            q = re.search(r"「(.+)」", subject)
            title = (q.group(1) if q else subject).rstrip("…").strip()
            if len(title) > len(t["title"]):
                t["title"] = title
            a = RE_SHIME.search(body)
            due = _when(a.groups(), sent, True) if a else None
            if not due:
                b = RE_KIGEN.search(body)
                due = _when(b.groups(), sent, True) if b else None
            if due and (t["sent"] is None or sent >= t["sent"]):   # 直された時は新しいメールの締切を使う
                t["sent"], t["due"], t["course"] = sent, due, _course(body)
    finally:
        try:
            M.logout()
        except Exception:
            pass
    out = []
    for t in tasks.values():
        if t["done"] or not t["due"]:
            continue
        name = t["title"] + ("（フォーム提出なので、出したかは分からない）" if t["form"] else "")
        out.append((t["due"], f"{t['course']}（Classroom）", name, None))
    return out


# ---------- まとめ ----------
def parse(s):
    return datetime.strptime(s, "%Y-%m-%d %H:%M:%S").replace(tzinfo=JST) if s else None


def course_name(full):
    return full.split(" (")[0].split("(")[0].strip()


def excluded(full):
    name = course_name(full)
    return any(name.startswith(x) or x in name for x in CONFIG["exclude_courses"])


def build(items, now, classroom=(), cr_error=None):
    todo, skipped, nodue = [], 0, []
    for x in items:
        end = parse(x["end"])
        if x["done"] or ignored(x["course"], x["name"]):
            continue
        if not end:
            # 締切の設定が無い未提出。今学期（作られて150日以内）の分だけ別に出す
            made = parse(x.get("created") or x.get("start"))
            if made and made > now - timedelta(days=150) and not excluded(x["course"]):
                nodue.append(f"・{course_name(x['course'])}　{x['name'].strip()}")
            continue
        if end <= now:
            continue
        if excluded(x["course"]):
            skipped += 1
            continue
        name = x["name"].strip() + ("（開いた記録だけあり。未提出）" if x.get("opened_only") else "")
        todo.append((end, course_name(x["course"]), name, parse(x["start"])))
    for t in classroom:
        if t[0] > now and not excluded(t[1]):
            todo.append(t)
    todo.sort(key=lambda t: (t[0], t[1], t[2]))
    soon_line = (now + timedelta(days=2)).replace(hour=0, minute=0, second=0, microsecond=0)   # 明日の終わりまで
    soon = [t for t in todo if t[0] < soon_line]
    later = [t for t in todo if t[0] >= soon_line]

    def short(course, name):
        name = re.sub(r"\d{4}年度", "", name)
        name = re.sub(r"^【[^】]*】", "", name).replace(course, "").strip(" 　_-")
        return name or "課題"

    def line(t):
        end, course, name, start = t
        note = ""
        if name.endswith("（開いた記録だけあり。未提出）"):
            name, note = name[:-len("（開いた記録だけあり。未提出）")], "　※開いただけで未提出"
        out = [f"{end.month}/{end.day}({WEEK[end.weekday()]}) {end:%H:%M}", course, short(course, name)]
        if note:
            out.append(note.strip("　"))
        if start and start > now:
            out.append(f"※{start.month}/{start.day} {start:%H:%M}から受付")
        return "\n".join(out) + "\n"

    parts = []
    if soon:
        parts += ["■ 今日・明日が締切", "", *map(line, soon)]
    if later:
        parts += ["■ それ以降" if soon else "■ 締切", "", *map(line, later)]
    if not todo:
        parts += ["■ 締切", "", "（未実施の課題はありません）", ""]
    if nodue:
        parts += ["■ 締切の設定が無い未提出", ""]
        for x in nodue:
            c, n = x.replace("・", "", 1).split("　", 1)
            parts += [c, n, ""]
    exams = sorted(x for x in EXAMS if x[0] >= now.replace(hour=0, minute=0))
    if exams:
        parts += ["■ 試験", ""]
        for w, course, d, end in exams:
            when = f"{w.month}/{w.day}({WEEK[w.weekday()]})" + (f" {w:%H:%M}〜{end or ''}" if end is not None else "")
            parts += [when, course, *d.split("・"), ""] if d else [when, course, ""]
    foot = []
    if skipped:
        foot.append(f"教職の科目 {skipped}件は外しています")
    if cr_error:
        foot.append(f"Classroom の通知メールは読めなかった：{cr_error}")
    parts += [f"（{x}）" for x in foot]
    parts += [f"取得：{now:%m/%d %H:%M}", PORTAL_HOME]
    subject = f"【{PREFIX}】未実施{len(todo)}件" + (f"（今日・明日 {len(soon)}件）" if soon else "")

    # ---- HTML 版（スマホの Gmail で見る前提。style はすべて直書き） ----
    global LAST_HTML
    from html import escape as E
    PALETTE = [("#2563eb", "#e8efff"), ("#0d9488", "#e0f5f2"), ("#c2410c", "#fdeee4"), ("#7c3aed", "#f0e9ff"),
               ("#be185d", "#fde7f1"), ("#15803d", "#e4f5e9"), ("#a16207", "#fbf3da"), ("#0369a1", "#e2f1fb")]

    def tag(course):
        fg, bg = PALETTE[sum(map(ord, course)) % len(PALETTE)]
        return (f'<span style="display:inline-block;background:{bg};color:{fg};font-weight:700;font-size:13px;'
                f'padding:3px 10px;border-radius:999px;">{E(course)}</span>')

    def urgency(d):
        days = (d.date() - now.date()).days
        if days <= 0:
            return "#e5484d", "今日まで"
        if days == 1:
            return "#e5484d", "明日まで"
        if days <= 3:
            return "#f76b15", f"あと{days}日"
        if days <= 7:
            return "#d99a00", f"あと{days}日"
        return "#6b7a99", f"あと{days}日"

    def chip(text, fg="#555", bg="#f1f2f4"):
        return (f'<span style="display:inline-block;background:{bg};color:{fg};font-size:12px;padding:3px 8px;'
                f'border-radius:6px;margin:6px 6px 0 0;">{E(text)}</span>')

    def card(color, badge, when, course, title, chips=""):
        return (f'<div style="background:#ffffff;border-radius:14px;border-left:6px solid {color};padding:14px 16px;'
                f'margin:0 0 12px;box-shadow:0 1px 3px rgba(0,0,0,.08);">'
                f'<div style="font-size:18px;font-weight:800;color:#111;">{E(when)}'
                + (f' <span style="display:inline-block;vertical-align:2px;margin-left:6px;background:{color};color:#fff;'
                   f'font-size:12px;font-weight:700;padding:2px 9px;border-radius:999px;">{E(badge)}</span>' if badge else "")
                + f'</div><div style="margin-top:8px;">{tag(course)}</div>'
                + (f'<div style="margin-top:8px;font-size:16px;color:#222;line-height:1.5;">{E(title)}</div>' if title else "")
                + (f'<div>{chips}</div>' if chips else "") + '</div>')

    def head(text, sub=""):
        return (f'<div style="margin:22px 2px 10px;font-size:14px;font-weight:800;color:#444;letter-spacing:.05em;">{E(text)}'
                + (f'<span style="font-weight:400;color:#888;margin-left:8px;">{E(sub)}</span>' if sub else "") + '</div>')

    def task_card(t):
        end, course, name, start = t
        opened = name.endswith("（開いた記録だけあり。未提出）")
        if opened:
            name = name[:-len("（開いた記録だけあり。未提出）")]
        color, badge = urgency(end)
        chips = ""
        if opened:
            chips += chip("開いただけで未提出", "#c62828", "#fdecec")
        if start and start > now:
            chips += chip(f"{start.month}/{start.day} {start:%H:%M} から受付")
        if "（フォーム提出なので、出したかは分からない）" in name:
            name = name.replace("（フォーム提出なので、出したかは分からない）", "")
            chips += chip("フォーム提出：出したかは分からない")
        when = f"{end.month}/{end.day}({WEEK[end.weekday()]}) {end:%H:%M}"
        return card(color, badge, when, course, short(course, name), chips)

    h = ['<div style="background:#f3f4f7;padding:16px 12px;font-family:-apple-system,\'Hiragino Sans\',\'Hiragino Kaku Gothic ProN\',sans-serif;">',
         f'<div style="font-size:22px;font-weight:900;color:#111;margin:4px 2px 2px;">📚 締切まとめ</div>',
         f'<div style="font-size:13px;color:#777;margin:0 2px;">未実施 {len(todo)}件'
         + (f'・<span style="color:#e5484d;font-weight:700;">今日・明日 {len(soon)}件</span>' if soon else "")
         + f'・{now.month}/{now.day} {now:%H:%M} 時点</div>']
    if soon:
        h.append(head("🔥 今日・明日が締切"))
        h += [task_card(t) for t in soon]
    if later:
        h.append(head("📝 それ以降" if soon else "📝 締切"))
        h += [task_card(t) for t in later]
    if not todo:
        h.append(head("📝 締切"))
        h.append('<div style="color:#666;padding:6px 2px;">未実施の課題はありません 🎉</div>')
    if nodue:
        h.append(head("📎 締切の設定が無い未提出"))
        for x in nodue:
            c, n = x.replace("・", "", 1).split("　", 1)
            h.append(card("#9aa0ad", "", "締切なし", c, n))
    if exams:
        h.append(head("🎓 試験"))
        for w, course, d, end in exams:
            color, badge = urgency(w)
            when = f"{w.month}/{w.day}({WEEK[w.weekday()]})" + (f" {w:%H:%M}〜{end or ''}" if end is not None else "")
            chips = "".join(chip(x, "#5b21b6", "#f0e9ff") for x in d.split("・")) if d else ""
            h.append(card("#8e4ec6", badge, when, course, "", chips))
    h.append(f'<div style="text-align:center;margin:20px 0 6px;"><a href="{E(PORTAL_HOME)}" style="display:inline-block;'
             f'background:#111;color:#fff;text-decoration:none;font-weight:700;font-size:14px;padding:11px 22px;'
             f'border-radius:999px;">ホッピーを開く</a></div>')
    if foot:
        h.append('<div style="font-size:12px;color:#999;text-align:center;margin-top:8px;">' + "<br>".join(map(E, foot)) + '</div>')
    h.append('</div>')
    LAST_HTML = "".join(h)
    return subject, "\n".join(parts)


LAST_HTML = None


# ---------- メール ----------
def send(subject, body, html=None):
    account, app_password = keychain("gmail")
    app_password = "".join(app_password.split())   # Google が見せる「xxxx xxxx xxxx xxxx」の空白を外す
    if html:
        from email.mime.multipart import MIMEMultipart
        msg = MIMEMultipart("alternative")
        msg.attach(MIMEText(body, "plain", "utf-8"))
        msg.attach(MIMEText(html, "html", "utf-8"))
    else:
        msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = Header(subject, "utf-8")
    msg["From"] = account
    msg["To"] = CONFIG["to"]
    msg["Date"] = formatdate(localtime=True)
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=60) as s:
            s.ehlo()
            try:
                s.login(account, app_password)
            except smtplib.SMTPAuthenticationError:
                raise Fail("Gmail にログインできない（Secrets の GMAIL_APP_PASSWORD が違う可能性）")
            s.sendmail(account, [CONFIG["to"]], msg.as_string())
    except smtplib.SMTPServerDisconnected as e:
        raise Fail(f"Gmail との接続が途中で切れた（{e}）")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--login", action="store_true", help="画面ありで開き、自分でログインして状態を保存する")
    ap.add_argument("--dry", action="store_true", help="メールを送らず中身を出すだけ")
    args = ap.parse_args()
    import time
    try:
        # ネット切れ・大学側の一時的なエラーは、待ってやり直す（最大3回。間は2分・5分）。
        # ID・パスワード違いや多要素認証など、待っても直らないものはすぐ失敗にする。
        waits = [120, 300]
        for attempt in range(3):
            if not args.login and not wait_online():
                raise Transient("15分待ってもネットにつながらなかった（Mac がオフラインかテザリング切れ）")
            try:
                items = fetch_tasks(headed=args.login)
                break
            except Exception as e:
                transient = isinstance(e, Transient) or (not isinstance(e, Fail) and any(
                    w in str(e) for w in ("ERR_INTERNET_DISCONNECTED", "ERR_NAME_NOT_RESOLVED", "ERR_NETWORK_CHANGED",
                                          "ERR_CONNECTION", "Timeout")))
                if not transient or attempt == 2 or args.login:
                    raise
                log(f"一時的な失敗（{attempt + 1}回目）：{str(e)[:120]} → {waits[attempt] // 60}分後にやり直す")
                time.sleep(waits[attempt])
        now = datetime.now(JST)
        classroom, cr_error = [], None
        try:
            classroom = fetch_classroom()
        except Exception as e:
            cr_error = str(e) if isinstance(e, Fail) else f"{type(e).__name__}: {str(e)[:100]}"
            log("Classroom 失敗：" + cr_error)
        subject, body = build(items, now, classroom, cr_error)
    except Exception as e:
        reason = str(e) if isinstance(e, Fail) else f"想定外のエラー：{type(e).__name__}: {str(e)[:150]}"
        reason = reason.replace("\n", " ")
        log("失敗：" + reason)
        print("失敗：" + reason)
        if not isinstance(e, Fail):
            log(traceback.format_exc(limit=3).replace("\n", " | "))
        if args.dry:
            print("取得失敗：" + reason)
            return 1
        try:
            wait_online(300)   # ネット切れのまま失敗メールを送ろうとして落ちるのを防ぐ
            send(f"【{PREFIX}】取得失敗", reason)
        except Exception as e2:
            log(f"失敗メールも送れなかった：{type(e2).__name__}: {str(e2)[:150]}")
        return 1
    if args.dry:
        print(subject + f"（本文 {len(body.splitlines())} 行。公開ログなので本文は出さない）")
        log("dry：" + subject)
        return 0
    try:
        send(subject, body, LAST_HTML)
    except Exception as e:
        log(f"メールを送れなかった：{type(e).__name__}: {str(e)[:150]}")
        return 1
    log("送信：" + subject)
    print("送信しました：" + subject)
    return 0


if __name__ == "__main__":
    sys.exit(main())
