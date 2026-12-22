"""
每日奖励检查（青龙版，数据源改为自建 Webhook Hub）

业务规则：
  - 业务日界：每天 04:00（Asia/Shanghai）；检查范围 = 今日 04:00 至脚本运行时刻
  - 命中条件：来源为 BetterGI（可配置），内容同时包含 daily.reward 与 已领取（关键字可配置）
  - 有记录 → 日志「已有记录，无需提醒」，不发邮件
  - 无记录 → 发送「每日奖励未领取提醒」邮件
  - 脚本异常（连不上 API/数据库、代码异常等）→ 发送「失败告警」邮件并输出堆栈

定时任务（cron）: 0 9 * * *   （每天 9 点，时区固定 Asia/Shanghai）

数据来源两种模式（二选一，用 WEBHOOK_DATA_MODE 选择）:
  A. HTTP 只读 API（默认，api）：只需要 requests
     WEBHOOK_API_BASE    Webhook Hub 地址，如 http://192.168.1.10:8787 或 http://host.docker.internal:8787
     WEBHOOK_READ_TOKEN  Webhook Hub 的 READ_API_TOKEN
  B. 直连 MySQL（mysql）：需要 pip3 install pymysql，使用只读账号
     WEBHOOK_MYSQL_HOST / WEBHOOK_MYSQL_PORT / WEBHOOK_MYSQL_USER / WEBHOOK_MYSQL_PASSWORD / WEBHOOK_MYSQL_DATABASE

通用可选环境变量（青龙「环境变量」中添加，不加就用默认值）:
  WEBHOOK_SOURCE           来源标题，默认 bettergi
  WEBHOOK_KEYWORD_DAILY    关键字 1，默认 daily.reward（同时匹配 [daily.reward]）
  WEBHOOK_KEYWORD_CLAIMED  关键字 2，默认 已领取
  WEBHOOK_DAY_START_HOUR   业务日界小时，默认 4（填 0 表示自然日 0 点起算）
  XXXTUI_SMTP_SERVER       默认 smtp.163.com
  XXXTUI_SMTP_PORT         默认 465
  XXXTUI_MAIL_USER         发件邮箱地址
  XXXTUI_MAIL_PASS         邮箱授权码（不是登录密码）
  XXXTUI_MAIL_TO           收件邮箱地址，多个用逗号分隔
  XXXTUI_MAIL_FROMNAME     发件人显示名，默认 1panel-ali

用法:
  python3 check_daily_reward.py              # 正常执行一次检查
  python3 check_daily_reward.py --test-email # 只发一封测试邮件验证邮箱配置
"""
import argparse
import logging
import os
import re
import smtplib
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

try:
    import requests
except ImportError:  # 方便给出明确提示
    requests = None

# 固定业务时区：青龙 Docker 环境可能是 UTC，必须显式指定避免 4 点日界漂移
try:
    from zoneinfo import ZoneInfo

    TZ = ZoneInfo("Asia/Shanghai")
except Exception:  # 极少数环境缺 zoneinfo/tzdata，退回固定 UTC+8
    TZ = timezone(timedelta(hours=8))

REQUEST_TIMEOUT = (5, 15)
MAX_RETRIES = 3
RETRY_BACKOFF = 2


def now():
    """当前业务时间（Asia/Shanghai，无时区信息的本地时间，与 MySQL DATETIME 对齐）"""
    return datetime.now(TZ).replace(tzinfo=None)


def setup_logging():
    """日志只输出到 stdout，青龙日志面板直接可见"""
    logger = logging.getLogger("daily_reward")
    logger.setLevel(logging.INFO)
    if logger.handlers:
        return logger
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    logger.addHandler(sh)
    return logger


log = setup_logging()


def env(name, default=""):
    return (os.environ.get(name) or default).strip()


def day_start_hour():
    """业务日界小时（默认 4 点，可用 WEBHOOK_DAY_START_HOUR 修改，0 表示自然日 0 点）"""
    raw = env("WEBHOOK_DAY_START_HOUR", "4")
    try:
        hour = int(raw)
    except ValueError:
        return 4
    return hour if 0 <= hour <= 23 else 4


def today_business_start():
    """今日业务日界（默认 04:00，Asia/Shanghai）"""
    return now().replace(hour=day_start_hour(), minute=0, second=0, microsecond=0)


_UNICODE_ESCAPE_RE = re.compile(r"\\u([0-9a-fA-F]{4})")


def decode_unicode_escapes(text):
    """把 JSON 里的 \\uXXXX 转义还原成字符，避免 BetterGI 等发送端转义中文导致关键字匹配失败。"""
    if not text or "\\u" not in text:
        return text or ""
    return _UNICODE_ESCAPE_RE.sub(lambda m: chr(int(m.group(1), 16)), text)


def match_keywords(item):
    """内容同时包含两个关键字才算命中（原始内容或解码 \\uXXXX 后的内容任一满足即可）"""
    kw1 = env("WEBHOOK_KEYWORD_DAILY", "daily.reward")
    kw2 = env("WEBHOOK_KEYWORD_CLAIMED", "已领取")
    parts = [item.get("text_content") or "", item.get("body") or ""]
    decoded = [decode_unicode_escapes(part) for part in parts]
    content = "\n".join(parts + decoded)
    return kw1 in content and kw2 in content


def fetch_from_api(today_4am, now_dt):
    """模式 A：通过 Webhook Hub 只读 API 查询（requests）"""
    if requests is None:
        raise RuntimeError("缺少 requests 依赖，请在青龙中执行: pip3 install requests")

    base = env("WEBHOOK_API_BASE", "http://host.docker.internal:8787").rstrip("/")
    token = env("WEBHOOK_READ_TOKEN")
    if not token:
        raise RuntimeError("缺少环境变量 WEBHOOK_READ_TOKEN（Webhook Hub 的 READ_API_TOKEN）")

    url = f"{base}/api/messages"
    params = {
        "source": env("WEBHOOK_SOURCE", "bettergi"),
        "since": today_4am.strftime("%Y-%m-%d %H:%M:%S"),
        "until": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
        "limit": 500,
        "token": token,
    }

    last_err = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            resp = requests.get(url, params=params, timeout=REQUEST_TIMEOUT)
            if resp.status_code == 401:
                raise RuntimeError("Webhook Hub 返回 401：WEBHOOK_READ_TOKEN 不正确")
            if resp.status_code == 503:
                raise RuntimeError("Webhook Hub 返回 503：未配置 READ_API_TOKEN 或数据库不可用")
            resp.raise_for_status()
            data = resp.json()
            break
        except RuntimeError:
            raise
        except OSError as e:
            # requests 的 ConnectionError / Timeout 都是 RequestException(OSError) 子类
            last_err = e
            if attempt < MAX_RETRIES:
                wait = RETRY_BACKOFF ** attempt
                log.warning(f"  请求 Webhook Hub 失败({attempt}/{MAX_RETRIES}): {e}，{wait}秒后重试...")
                time.sleep(wait)
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(f"调用 Webhook Hub 查询接口失败: {e}") from e
    else:
        raise RuntimeError(f"连续 {MAX_RETRIES} 次请求 Webhook Hub 失败: {last_err}")

    if not data.get("ok"):
        raise RuntimeError(f"Webhook Hub 返回异常: {data}")
    return data.get("items") or []


def fetch_from_mysql(today_4am, now_dt):
    """模式 B：青龙直连 MySQL 只读查询（pymysql）"""
    try:
        import pymysql
    except ImportError as e:
        raise RuntimeError("缺少 pymysql 依赖，请在青龙中执行: pip3 install pymysql") from e

    host = env("WEBHOOK_MYSQL_HOST")
    user = env("WEBHOOK_MYSQL_USER")
    password = os.environ.get("WEBHOOK_MYSQL_PASSWORD") or ""
    database = env("WEBHOOK_MYSQL_DATABASE", "webhook_hub")
    port = int(env("WEBHOOK_MYSQL_PORT", "3306") or "3306")
    if not host or not user:
        raise RuntimeError("缺少环境变量 WEBHOOK_MYSQL_HOST / WEBHOOK_MYSQL_USER")

    source = env("WEBHOOK_SOURCE", "bettergi")

    # 不把关键字放进 SQL：发送端可能把中文写成 \uXXXX 转义，交给本地解码后再匹配
    conn = pymysql.connect(
        host=host,
        port=port,
        user=user,
        password=password,
        database=database,
        charset="utf8mb4",
        connect_timeout=5,
        read_timeout=15,
        cursorclass=pymysql.cursors.DictCursor,
    )
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, source, received_at, body, text_content FROM messages
                WHERE source = %s AND received_at >= %s AND received_at <= %s
                ORDER BY received_at DESC, id DESC
                LIMIT 500
                """,
                (source, today_4am, now_dt),
            )
            return list(cur.fetchall())
    finally:
        conn.close()


def has_daily_reward():
    """查询今日业务日界（默认 4 点）后是否存在同时包含两个关键字的消息"""
    now_dt = now()
    today_4am = today_business_start()
    mode = env("WEBHOOK_DATA_MODE", "api").lower()
    log.info(f"业务日界: {today_4am.strftime('%Y-%m-%d %H:%M:%S')}，检查范围至 {now_dt.strftime('%Y-%m-%d %H:%M:%S')}，数据模式: {mode}")
    log.info(
        "命中条件: source=%s 且内容同时包含「%s」与「%s」"
        % (env("WEBHOOK_SOURCE", "bettergi"), env("WEBHOOK_KEYWORD_DAILY", "daily.reward"), env("WEBHOOK_KEYWORD_CLAIMED", "已领取"))
    )

    if mode == "mysql":
        records = fetch_from_mysql(today_4am, now_dt)
    elif mode == "api":
        records = fetch_from_api(today_4am, now_dt)
    else:
        raise RuntimeError(f"未知的 WEBHOOK_DATA_MODE: {mode}（可选 api / mysql）")

    # 本地再按时间与关键字过滤一遍（兼容 \uXXXX 转义），避免服务端筛选差异
    matched = [r for r in records if match_keywords(r)]
    if matched:
        log.info(f"找到 {len(matched)} 条符合条件的奖励领取记录")
        for row in matched[:5]:
            log.info(f"  id={row.get('id')} | {row.get('received_at')} | {str(row.get('body') or '')[:60]}")
        return True
    return False


def send_email_alert(subject=None, body=None):
    """发送邮件提醒，可自定义主题和正文；不传则为默认的「未领取提醒」
    配置优先级：青龙环境变量 > 脚本内默认值"""
    smtp_server = os.environ.get("XXXTUI_SMTP_SERVER", "smtp.163.com")
    smtp_port = int(os.environ.get("XXXTUI_SMTP_PORT", "465"))
    sender_name = os.environ.get("XXXTUI_MAIL_FROMNAME", "1panel-ali")
    sender_email = os.environ.get("XXXTUI_MAIL_USER", "zlzzz122@163.com")
    password = os.environ.get("XXXTUI_MAIL_PASS", "")
    recipient = os.environ.get("XXXTUI_MAIL_TO", "1554764876@qq.com")
    recipients = [r.strip() for r in recipient.split(",") if r.strip()]

    msg = MIMEMultipart()
    msg["From"] = f"{sender_name} <{sender_email}>"
    msg["To"] = ", ".join(recipients)
    msg["Subject"] = Header(subject or "每日奖励未领取提醒", "utf-8")

    if body is None:
        today = now().strftime("%Y-%m-%d")
        kw1 = env("WEBHOOK_KEYWORD_DAILY", "daily.reward")
        kw2 = env("WEBHOOK_KEYWORD_CLAIMED", "已领取")
        body = (
            f"今日（{today}）{day_start_hour()} 点后未检测到同时包含「{kw1}」与「{kw2}」的消息记录，"
            "请及时检查！"
        )
    msg.attach(MIMEText(body, "plain", "utf-8"))

    try:
        server = smtplib.SMTP_SSL(smtp_server, smtp_port)
        server.login(sender_email, password)
        server.sendmail(sender_email, recipients, msg.as_string())
        server.quit()
        log.info("邮件发送成功！")
        return True
    except Exception as e:  # noqa: BLE001
        log.error(f"邮件发送失败: {e}")
        return False


def run_check():
    """执行检查主流程"""
    log.info(f"当前时间: {now().strftime('%Y-%m-%d %H:%M:%S')} (时区: Asia/Shanghai)")

    has_reward = has_daily_reward()

    if has_reward:
        log.info("已有记录，无需提醒")
    else:
        log.info("检查范围内未找到符合条件的奖励领取记录，发送邮件提醒...")
        send_email_alert()


def main():
    parser = argparse.ArgumentParser(description="每日奖励检查（青龙版，数据源：Webhook Hub）")
    parser.add_argument("--test-email", action="store_true", help="只发送一封测试邮件验证邮箱配置后退出")
    args = parser.parse_args()

    if args.test_email:
        ok = send_email_alert(
            subject="[测试] 每日奖励检查脚本邮箱配置正常",
            body=f"这是一封测试邮件，收到即说明青龙上的邮箱推送配置正常。\n\n发送时间: {now().strftime('%Y-%m-%d %H:%M:%S')}",
        )
        sys.exit(0 if ok else 1)

    try:
        run_check()
    except Exception as e:  # noqa: BLE001
        tb = traceback.format_exc()
        log.error(f"脚本执行失败: {e}\n{tb}")
        log.info("发送失败告警邮件...")
        send_email_alert(
            subject=f"[失败告警] 每日奖励检查脚本异常 {now().strftime('%Y-%m-%d %H:%M')}",
            body=f"检查脚本执行失败，请及时排查！\n\n时间: {now().strftime('%Y-%m-%d %H:%M:%S')}\n\n错误信息:\n{tb}",
        )
        raise


if __name__ == "__main__":
    main()