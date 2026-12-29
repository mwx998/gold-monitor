#!/usr/bin/env python3
# 小黄鱼数据工坊 金价监控 - GitHub Actions 最终加固版
# 推送: Server酱(Secrets: SERVERCHAN_KEY) + PushPlus(Secrets: PUSHPLUS_TOKEN)
# 令牌: Secrets: GOLD_TOKEN
# 设计要点:
#   - 网络请求自动重试(2次), 4xx 不重试(鉴权错误重试无意义); 连续失败才告警
#   - 跌破/收复 只在穿越瞬间提醒; 定盘价低于阈值每家每天一次
#   - PushPlus: 工作日 8-20 点每整点推送行情(13条/天)
#   - Server酱 + PushPlus 双通道: 事件提醒与晚报两边都发, 任一条送达即可
#   - 周末(北京时间)休市不播报; 数据时间未变化不写入历史
#   - 令牌过期/接口异常时降级为仅定盘价监控(不整体停摆), 每日最多告警一次
#   - 价格值类型防御; 令牌恢复后自动清除页面"已中断"标记
import time, secrets, json, hashlib, hmac, urllib.request, urllib.parse, urllib.error, os, re, ssl

TOKEN = os.environ.get("GOLD_TOKEN", "")
SCT_KEY = os.environ.get("SERVERCHAN_KEY", "")
PP_TOKEN = os.environ.get("PUSHPLUS_TOKEN", "")   # PushPlus（主通道，200条/天）
THRESHOLD = 765.0          # 银行小金条跌破该价提醒
EVENING_REPORT = (21, 30)   # 每日21:30档播报当日高低价（北京时间，落在21:30后的首次运行执行）
HOURLY_RANGE = (8, 20)      # PushPlus 每小时行情播报时间窗（含8点~20点整点，仅工作日）
BASE = "https://mp.68gold.cn"
STATE = "gold_state.json"
HTML = "index.html"
HISTORY = "history.json"

BANK_PREFIX = ("工商", "建设", "交通", "招商", "中行", "农行", "邮储", "中信", "兴业", "平安", "民生", "浦发", "中国黄金")
SHOW = [("ICBC","工商银行","5g"),("CCB","建设银行","5g"),("BCM","交通银行","10g"),
        ("CMB","招商银行","10g"),("SGE","上金所","1g"),("HKGX","香港金银","1g"),
        ("FX678","伦敦黄金",None),("FX678","纽约黄金12",None)]
UNIT = {"FX678": " 美元/盎司"}

# 补充银行实时行情（金投网 jijinhao 接口，银行牌价每日10:00左右定盘，盘中一般不再变）
# 注：银行投资金条本身是每日定盘价（不同于上金所实时大盘），接口的 q3/q4 高低价对银行无意义
JIJINHAO_CODES = {
    "JO_78649": "中行金条", "JO_78650": "农行传世之宝", "JO_78656": "浦发投资金条",
    "JO_78651": "邮储投资金条", "JO_94699": "中信投资金条", "JO_346542": "兴业投资金条",
    "JO_346444": "平安和谐金条",
    "JO_351185": "民生投资金条", "JO_351236": "中国黄金投资金条",
}
JIJINHAO_URL = "https://api.jijinhao.com/quoteCenter/realTime.htm"

def fetch_web_banks(retries=1):
    """拉取补充银行实时牌价，返回 {显示名: (价格, 更新时间HH:MM)}，失败返回 {}"""
    codes = ",".join(k for k, v in JIJINHAO_CODES.items() if v)
    last = None
    for _ in range(retries + 1):
        try:
            req = urllib.request.Request(f"{JIJINHAO_URL}?codes={codes}",
                headers={"User-Agent": "Mozilla/5.0", "Referer": "https://m.cngold.org/"})
            raw = urllib.request.urlopen(req, timeout=20).read().decode('utf8', 'replace')
            data = json.loads(re.search(r'quote_json\s*=\s*(\{.*\})', raw, re.S).group(1))
            from datetime import datetime as _dt, timedelta as _td
            out = {}
            for code, short in JIJINHAO_CODES.items():
                if not short: continue
                q = data.get(code) or {}
                v = q.get("q1")
                # 今日价未定盘(q1=0/缺失)时用昨收q2兜底，并标注日期以免误解为今日价
                is_prev = False
                if v is None or (isinstance(v,(int,float)) and float(v)==0):
                    v = q.get("q2")
                    is_prev = True
                if v is None: continue
                try: v = float(v)
                except (TypeError, ValueError): continue
                if not (100 < v < 2000):  # 合理范围
                    continue
                # 时间戳是 UTC，转北京时间（GitHub runner 为 UTC，显式 +8 小时）
                # 注意用 .get 取值：个别品种缺 time 字段时不能让整批 9 家一起丢失
                _qt = q.get("time")
                t = (_dt(1970, 1, 1) + _td(milliseconds=float(_qt)) + _td(hours=8)).strftime("%H:%M") if _qt else ""
                out[short] = (v, ("昨收 " if is_prev else "") + t)
            return out
        except Exception as e:
            last = e
            time.sleep(3)
    print("补充行情抓取失败（不影响主监控）:", last)
    return {}

_DAILY_CACHE = {}

def get_daily():
    """当日统计（含日内高低）。主流程与晚报各用一次，缓存避免重复请求。"""
    if "v" not in _DAILY_CACHE:
        try:
            _DAILY_CACHE["v"] = call_api("/api/miniprogram/statistics/daily").get("data", {}) or {}
        except Exception as e:
            print("日内统计获取失败（不影响主流程）:", e)
            _DAILY_CACHE["v"] = {}
    return _DAILY_CACHE["v"]

def load_history():
    """读取历史：兼容旧的单行 JSON 数组格式与新 JSONL（每行一条）格式"""
    if not os.path.exists(HISTORY):
        return []
    try:
        txt = open(HISTORY, encoding="utf-8").read().strip()
    except Exception:
        return []
    if not txt:
        return []
    if txt.startswith("["):
        try:
            return json.loads(txt)
        except Exception:
            return []
    out = []
    for line in txt.split("\n"):
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except Exception:
            pass
    return out

def now_bj():
    """北京时间 struct_time（GitHub runner 是 UTC）"""
    return time.gmtime(time.time() + 8 * 3600)

def call_api(path, token=None, method="GET", body="", retries=2):
    token = token if token is not None else TOKEN
    if not token:
        raise RuntimeError("GOLD_TOKEN 未配置（环境变量缺失）")
    """带重试的接口调用；重试仍失败抛出最后一次异常"""
    last_exc = None
    for attempt in range(retries + 1):
        ts = str(int(time.time()))
        nonce = f"{secrets.token_hex(4)}_{secrets.randbelow(1<<20):x}_{secrets.token_hex(10)}"
        msg = "\n".join([method, path, ts, nonce, hashlib.sha256(body.encode()).hexdigest()])
        sig = hmac.new(token.encode(), msg.encode(), hashlib.sha256).hexdigest()
        req = urllib.request.Request(BASE + path, data=body.encode() if body else None, method=method, headers={
            "X-MP-Timestamp": ts, "X-MP-Nonce": nonce, "X-MP-Signature": sig,
            "Authorization": "Bearer " + token, "Content-Type": "application/json",
            "User-Agent": "Mozilla/5.0 MicroMessenger/7.0.20.1781 MiniProgramEnv/Windows"})
        try:
            return json.loads(urllib.request.urlopen(req, timeout=20).read())
        except urllib.error.URLError as _ue:
            # SSL 证书过期：数据源本身仍正常，仅证书到期（服务商续期滞后）。
            # 这类情况若直接放弃，会导致实时行情整体停摆数小时~数天。
            # 处理：改用不校验证书的方式重试一次，并明确告警（价格另有 100<价<2000 合理性校验兜底）。
            _r = str(getattr(_ue, "reason", _ue))
            if "CERTIFICATE_VERIFY_FAILED" in _r or "certificate has expired" in _r:
                print("⚠ SSL 证书验证失败（证书可能已过期），改用不校验证书重试：", _r[:80])
                try:
                    _ctx = ssl._create_unverified_context()
                    _resp = urllib.request.urlopen(req, timeout=20, context=_ctx).read()
                    globals()["_SSL_FALLBACK"] = True
                    return json.loads(_resp)
                except Exception as _e2:
                    last_exc = _e2
                    if attempt < retries:
                        time.sleep(3)
                    continue
            last_exc = _ue
            if attempt < retries:
                time.sleep(3)
            continue
        except urllib.error.HTTPError as e:
            # 4xx 是客户端/鉴权类永久错误（如令牌过期401），重试无意义且白等，
            # 直接抛出交由上层做"每日一次"告警；5xx 才值得重试。
            if 400 <= e.code < 500:
                raise
            last_exc = e
            if attempt < retries:
                time.sleep(3)
        except (urllib.error.URLError, TimeoutError, ConnectionError, json.JSONDecodeError) as e:
            last_exc = e
            if attempt < retries:
                time.sleep(3)
    raise last_exc

def serverchan(title, text, retries=1):
    """Server酱推送，失败自动重试一次"""
    if not SCT_KEY:
        print("SERVERCHAN_KEY 未配置，跳过微信推送")
        return False
    data = urllib.parse.urlencode({"title": title, "desp": text}).encode()
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(f"https://sctapi.ftqq.com/{SCT_KEY}.send", data=data)
            r = json.loads(urllib.request.urlopen(req, timeout=15).read())
            ok = r.get("code") == 0
            print("微信推送:", "PUSH_OK" if ok else r)
            if ok or attempt >= retries:
                return ok
        except Exception as e:
            print(f"微信推送失败(尝试{attempt+1}):", e)
            if attempt >= retries:
                return False
            time.sleep(3)
    return False

def pushplus(title, text, retries=1):
    """PushPlus 推送（主通道），失败返回 False"""
    if not PP_TOKEN:
        return False
    data = urllib.parse.urlencode({
        "token": PP_TOKEN, "title": title[:100],
        "content": text, "template": "markdown",
    }).encode()
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request("https://www.pushplus.plus/send", data=data)
            r = json.loads(urllib.request.urlopen(req, timeout=15).read())
            ok = r.get("code") == 200
            if ok:
                print("微信推送: PUSH_OK (pushplus)")
                return True
            print("pushplus 失败:", r.get("msg") or r)
            # 未实名/额度耗尽等硬错误，直接降级到备用通道
            if attempt >= retries:
                return False
        except Exception as e:
            print(f"pushplus 异常(尝试{attempt+1}):", e)
            if attempt >= retries:
                return False
            time.sleep(3)
    return False

def notify(title, text):
    """事件提醒入口：双通道并行发送（任一条成功即视为送达）。
    Server酱 免费额度仅 5 条/天，PushPlus 有 200 条/天；
    两边都发可避免单一通道限流/超时导致漏报。
    并行可把最坏耗时从两次超时累加(约30秒)压到单次超时(15秒)。"""
    import threading
    res = {}
    def _sc():
        try: res["sc"] = serverchan(title, text)
        except Exception as e: print("serverchan 异常:", e); res["sc"] = False
    def _pp():
        try: res["pp"] = pushplus(title, text)
        except Exception as e: print("pushplus 异常:", e); res["pp"] = False
    ths = []
    if SCT_KEY: ths.append(threading.Thread(target=_sc))
    if PP_TOKEN: ths.append(threading.Thread(target=_pp))
    for t in ths: t.start()
    for t in ths: t.join()
    ok = bool(res.get("sc") or res.get("pp"))
    if not ok:
        print("所有推送通道均失败")
    else:
        # 标记本轮发生了推送，workflow 收到后立即 push，保证页面与推送同步
        try:
            open("push_now.flag", "w").write("1")
        except Exception:
            pass
    return ok

def main():
    # ── 1. 拉取数据（含令牌过期/接口异常通知） ──
    try:
        raw = call_api("/api/miniprogram/latest")
    except urllib.error.HTTPError as e:
        # 令牌过期/接口异常：同一天只告警一次，避免每10分钟刷爆 Server酱 免费额度
        try:
            _st = json.load(open(STATE)) if os.path.exists(STATE) else {}
        except Exception:
            _st = {}
        _today = time.strftime("%Y-%m-%d", now_bj())
        _key = "token_alert_date" if e.code in (401, 403) else "error_alert_date"
        _already = _st.get(_key) == _today
        # 记录异常状态，供网页展示
        _st["last_error"] = {"code": e.code, "time": time.strftime("%Y-%m-%d %H:%M:%S", now_bj()),
                             "msg": "令牌已过期，请重新抓包换新令牌" if e.code in (401, 403) else "接口异常 HTTP %d" % e.code}
        _st["ts"] = time.time()
        json.dump(_st, open(STATE, "w"), ensure_ascii=False)
        if not _already:
            if e.code in (401, 403):
                _ok = notify("🔴 金价监控令牌过期", "接口返回 %d，需要重新用 Fiddler 抓包换新令牌，否则监控已停摆。\n（今日仅提醒一次，避免刷爆额度）" % e.code)
            else:
                _ok = notify("🔴 金价监控异常", "接口返回 HTTP %d，本次运行失败，自动重试。\n（今日仅提醒一次）" % e.code)
            # 仅在推送成功后才标记已告警，避免额度用尽时当天彻底收不到
            if _ok:
                _st[_key] = _today
                json.dump(_st, open(STATE, "w"), ensure_ascii=False)
            else:
                print("告警推送失败（额度可能已用尽），下一轮重试")
        else:
            print("令牌/接口异常（今日已告警过，跳过重复推送）: HTTP", e.code)
        # 降级：小黄鱼接口不可用时，继续用金投网定盘价监控，不让全部停摆
        raw = None
    except Exception as e:
        # 非 HTTPError 的异常（SSL 证书过期、DNS 失败、超时等）也必须留痕并告警，
        # 否则会"静默降级"：页面只剩 9 家定盘价，用户完全不知道实时行情已停。
        print("小黄鱼接口异常，降级为仅金投网数据：", e)
        try:
            _st2 = json.load(open(STATE)) if os.path.exists(STATE) else {}
        except Exception:
            _st2 = {}
        _today2 = time.strftime("%Y-%m-%d", now_bj())
        _msg = str(e)
        if "CERTIFICATE_VERIFY_FAILED" in _msg or "certificate has expired" in _msg:
            _reason = "数据源 SSL 证书已过期（服务商未续期），4家实时行情暂停，9家定盘价正常"
        elif "timed out" in _msg.lower() or "timeout" in _msg.lower():
            _reason = "数据源连接超时，4家实时行情暂停，9家定盘价正常"
        else:
            _reason = "数据源访问异常，4家实时行情暂停，9家定盘价正常"
        _st2["last_error"] = {"code": 0, "time": time.strftime("%Y-%m-%d %H:%M:%S", now_bj()), "msg": _reason}
        _st2["ts"] = time.time()
        json.dump(_st2, open(STATE, "w"), ensure_ascii=False)
        if _st2.get("error_alert_date") != _today2:
            if notify("🟡 金价实时行情暂停", _reason + "\n\n（今日仅提醒一次；监控未整体停摆）"):
                _st2["error_alert_date"] = _today2
                json.dump(_st2, open(STATE, "w"), ensure_ascii=False)
        raw = None

    d = (raw or {}).get("data") or {}
    mp_ok = bool(d.get("价格"))
    state = {}
    if os.path.exists(STATE):
        try:
            state = json.load(open(STATE))
        except Exception:
            state = {}
    prev = state.get("prices", {})
    history = load_history()   # 提前加载：整点播报需用它取"约1小时前"的价格做对比
    data_time = d.get("时间", "") or ""
    if not mp_ok:
        # 降级模式：小黄鱼接口不可用，仅展示金投网定盘价
        data_time = time.strftime("%Y-%m-%d %H:%M:%S", now_bj()) + "（降级·仅定盘价）"
    prices = d.get("价格") or {}
    diff_txt = ", ".join(f"{k.replace('_SGE','')} +{v:.2f}" for k, v in (d.get("价差") or {}).items())

    # ── 2. 解析品种价格（类型防御） ──
    cur, rows, md = {}, [], []
    for code, cname, spec in (SHOW if mp_ok else []):
        node = prices.get(code) or {}
        if spec:
            v = (node.get(spec) or {}).get("单价")
            label = f"{cname} {spec}"
        else:
            v = node.get("值")
            label = cname + UNIT.get(code, "")
        if v is None:
            continue
        try:
            v = float(v)
        except (TypeError, ValueError):
            continue
        if not (100 < v < 2000):
            continue
        cur[label] = v
        delta = ""
        if label in prev and abs(prev[label] - v) > 1e-9:
            dd = v - prev[label]
            delta = f"（{'↑' if dd > 0 else '↓'}{abs(dd):.2f}）"
        rows.append((label, v, delta, "up" if "↑" in delta else ("down" if "↓" in delta else "")))
        md.append(f"{label}: **{v:.2f}**{delta}")

    # 合并补充银行（金投网牌价，含更新时间）；失败不影响主监控
    try:
        web = fetch_web_banks()
    except Exception as e:
        print("补充行情异常（跳过）:", e)
        web = {}
    stale_labels = set()  # 用昨收兜底的品种（非今日价，不参与跌破判断，仅展示）
    if web:
        print("补充银行:", web)
        for label, (v, vt) in web.items():
            if label in cur: continue
            cur[label] = v
            if vt.startswith("昨收"):
                stale_labels.add(label)
            delta = ""
            if label in prev and abs(prev[label] - v) > 1e-9:
                dd = v - prev[label]
                delta = f"（{'↑' if dd > 0 else '↓'}{abs(dd):.2f}）"
            rows.append((f"{label}", v, f"（牌价{vt}）{delta}", "" if not delta else ("up" if "↑" in delta else "down")))
            md.append(f"{label}: **{v:.2f}**（牌价{vt}）{delta}")
    # 补充行情(JIJINHAO 9家)健康度计数：全丢或只剩零星几家都算异常，
    # 避免"悄悄少几家"而无人察觉（>=6 家视为正常）
    if len(web) >= 6:
        state["web_fail"] = 0
    else:
        state["web_fail"] = int(state.get("web_fail") or 0) + 1
        if web:
            print("⚠️ 补充银行仅返回 %d/%d 家：%s" % (len(web), len(JIJINHAO_CODES), list(web)))

    if not cur:
        # 两个数据源都没拿到：保持原状态不误报，但连续失败必须告警（否则监控静默失灵）
        print("⚠️ 接口未返回任何价格数据（数据源异常），本次跳过")
        state.pop("last_error", None)
        state["ts"] = time.time()
        _today0 = time.strftime("%Y-%m-%d", now_bj())
        state["allfail"] = int(state.get("allfail") or 0) + 1
        if state["allfail"] >= 3 and state.get("allfail_alert_date") != _today0:
            state["allfail_alert_date"] = _today0
            json.dump(state, open(STATE, "w"), ensure_ascii=False)
            notify("🔴 金价监控数据源全部失败",
                   "连续 %d 轮未取到任何价格（含补充银行牌价），监控实际已失效。\n"
                   "请检查令牌或数据源是否变更。" % state["allfail"])
            return
        json.dump(state, open(STATE, "w"), ensure_ascii=False)
        return
    state["allfail"] = 0

    # ── 3. 状态更新 ──
    # 降级模式(仅牌价)时不覆盖 prices，保留上次完整行情，避免恢复后涨跌箭头全部丢失
    if mp_ok:
        state.update({"ts": time.time(), "prices": cur, "data_time": data_time})
        # 接口恢复正常：清除中断标记，否则页面会长期挂着"监控已中断"红色告警条
        state.pop("last_error", None)
    else:
        state.update({"ts": time.time(), "data_time": data_time})
    json.dump(state, open(STATE, "w"), ensure_ascii=False)

    print(f"数据时间 {data_time}")
    for label, v, delta, _ in rows:
        print(f"{label}: {v:.2f} {delta}")

    # ── 4. 跌破/收复检测 ──
    alerts = []
    bj = now_bj()
    is_weekend = bj.tm_wday >= 5
    today = time.strftime("%Y-%m-%d", bj)
    # 9家银行牌价连续 6 轮(约1小时)取不到 → 提醒一次/天，避免静默丢数据
    if state.get("web_fail", 0) >= 6 and state.get("web_alert_date") != today:
        state["web_alert_date"] = today
        alerts.append("⚠️ 补充银行牌价连续 6 轮获取失败，中行/农行等 9 家行情暂时缺失（主监控不受影响）")
    realtime_banks = {f"{cn} {sp}" for _, cn, sp in SHOW if cn.startswith(BANK_PREFIX)}
    # 逐家状态机：只对本轮"确有数据"的银行判定穿越。
    # 旧实现用 any() 汇总：某家此前跌破、本轮该家数据缺失时，会把"缺席"误判成"收复"，
    # 并翻转 below 状态，导致次日再误报一次跌破。改为按银行逐家跟踪。
    now_below = {l for l, v in cur.items() if l in realtime_banks and v < THRESHOLD}
    prev_below = set(state.get("below_banks") or [])
    if not prev_below and state.get("below"):     # 兼容旧状态文件（只有 below 布尔）
        prev_below = {l for l, v in (state.get("prices") or {}).items()
                      if l in realtime_banks and isinstance(v, (int, float)) and v < THRESHOLD}
    if mp_ok:
        for label in sorted(now_below - prev_below):
            alerts.append(f"⚠️ {label} 现价 **{cur[label]:.2f}** 元/克，已跌破 {THRESHOLD:.0f} 元/克！")
        for label in sorted(prev_below - now_below):
            if label in cur:      # 仅当本轮确实拿到该家价格且已回到阈值上方，才算真收复
                alerts.append(f"✅ {label} 已收复 {THRESHOLD:.0f} 元/克（现 {cur[label]:.2f}）。")
        # 本轮缺数据的银行保留原状态，避免它下次出现时重复报"跌破"
        carry = prev_below - set(cur.keys())
        state["below_banks"] = sorted(now_below | carry)
        state["below"] = bool(now_below | carry)

    # 补充银行（每日定盘价）跌破检测：定盘价<765 → 每银行每天提醒一次
    try:
        fixed_alerted = state.get("fixed_alerted", {})
        fx_today = fixed_alerted.get("date") == today
        for label, v in cur.items():
            if label in realtime_banks or label in ("上金所 1g", "香港金银 1g") or label in stale_labels:
                continue
            if not (100 < v < 2000):
                continue
            if v < THRESHOLD and label not in (fixed_alerted.get("banks") or []):
                if not fx_today:
                    fixed_alerted = {"date": today, "banks": []}
                    fx_today = True
                alerts.append(f"⚠️ {label} 牌价 **{v:.2f}** 元/克，低于 {THRESHOLD:.0f}！")
                fixed_alerted["banks"].append(label)
        state["fixed_alerted"] = fixed_alerted
    except Exception as e:
        print("补充银行跌破检测异常:", e)

    # 日内最低兜底：瞬时跌破（采样间隙漏掉）也能发现，每银行每天最多提醒一次
    if mp_ok:
        try:
            daily = (get_daily().get("today") or {}).get("summary") or {}
            # 注意：这里必须用独立变量。绝不能覆盖外层 today，
            # 否则当数据源日期滞后(如仍未切到今日)时，晚报判重会被带偏导致重复发送。
            doy = daily.get("ICBC", {}).get("5g", {}).get("high_time", "")[:10] or today
            low_alerted = state.get("low_alerted", {})
            if low_alerted.get("date") != doy:
                low_alerted = {"date": doy, "banks": []}
            for code, cname, spec in SHOW:
                if not cname.startswith(BANK_PREFIX):
                    continue
                info = (daily.get(code) or {}).get(spec) or {}
                low = info.get("low")
                if low is None:
                    continue
                try: low = float(low)
                except (TypeError, ValueError): continue
                if not (100 < low < 2000):
                    continue
                if low < THRESHOLD and code not in low_alerted["banks"]:
                    low_time = (info.get("low_time") or "")[11:16]
                    alerts.append(f"⚠️ {cname} {spec} 日内最低 **{low:.2f}** 元/克（{low_time}），已触及 {THRESHOLD:.0f} 下方！")
                    low_alerted["banks"].append(code)
            state["low_alerted"] = low_alerted
        except Exception as e:
            print("日内统计获取失败（不影响主流程）:", e)

    json.dump(state, open(STATE, "w"), ensure_ascii=False)

    # ── 5. 微信推送 ──
    if alerts:
        body_md = "\n\n".join(alerts) + "\n\n---\n\n### 小黄鱼金价监控\n\n数据时间 " + data_time + "\n\n" + "\n\n".join(md)
        if diff_txt:
            body_md += "\n\n溢价(vs上金所)：" + diff_txt
        _has_low = any(("跌破" in a) or ("低于" in a) or ("日内最低" in a) or ("获取失败" in a) for a in alerts)
        _has_back = any("收复" in a for a in alerts)
        if _has_low and _has_back:
            title = f"⚠️ 部分跌破{THRESHOLD:.0f}／部分收复"
        elif _has_low:
            title = (f"⚠️ 金价盘中触及{THRESHOLD:.0f}下方"
                     if all("日内最低" in a for a in alerts) else f"⚠️ 金价跌破{THRESHOLD:.0f}提醒")
        elif _has_back:
            title = f"✅ 金价收复{THRESHOLD:.0f}"
        else:
            title = "⚠️ 金价监控提醒"
        notify(title, body_md)
    # ── 每小时行情播报（PushPlus 专属，工作日 8:00-20:00） ──
    hourly_sent = False
    # 降级模式(无实时4家行情)下仍然发整点播报：此时内容是9家定盘牌价，
    # 对用户仍有参考价值；完全不发会导致"一整天收不到任何消息"的误导。
    if PP_TOKEN and not is_weekend and HOURLY_RANGE[0] <= bj.tm_hour <= HOURLY_RANGE[1]:
        hh_key = f"{today} {bj.tm_hour:02d}"
        if state.get("hourly_key") != hh_key:
            lines_h = [f"### 金价行情 {bj.tm_hour:02d}:00", ""]
            if not mp_ok:
                lines_h.append("⚠️ 实时4家（工/建/交/招）数据源暂不可用，以下为银行定盘牌价")
                lines_h.append("")
            # 与"约1小时前"的采集对比（整点播报看小时级变化更有意义）；
            # 历史里找不到足够早的记录时退回上一次采样值
            prev_h = prev
            try:
                import datetime as _dtc
                _now_ts = time.mktime(time.strptime(today + " %02d:00:00" % bj.tm_hour, "%Y-%m-%d %H:%M:%S"))
                _best, _best_gap = None, 1e9
                for _x in (history or [])[-80:]:
                    try:
                        _xt = time.mktime(time.strptime(_x["time"][:19], "%Y-%m-%d %H:%M:%S"))
                    except Exception:
                        continue
                    _gap = abs((_now_ts - _xt) - 3600)   # 目标：恰好 1 小时前
                    if _gap < _best_gap and _x.get("prices"):
                        _best, _best_gap = _x["prices"], _gap
                if _best and _best_gap < 1800:   # 容差 30 分钟内才采用
                    prev_h = _best
            except Exception as _e:
                print("整点对比基准计算失败，退回上一轮:", _e)
            for label in [f"{cn} {sp}" for _, cn, sp in SHOW if cn.startswith(BANK_PREFIX)]:
                v = cur.get(label)
                if v is None:
                    continue
                arrow = ""
                pv = prev_h.get(label)
                if isinstance(pv, (int, float)) and pv > 0:
                    dlt = v - pv
                    if abs(dlt) >= 0.01:
                        arrow = "（↑%.2f）" % dlt if dlt > 0 else "（↓%.2f）" % abs(dlt)
                lines_h.append(f"**{label}**：{v:.2f} {arrow}")
            if web:
                lines_h.append("")
                lines_h.append("**其他银行牌价（每日定盘）**")
                for short, (v, vt) in web.items():
                    lines_h.append(f"{short}：{v:.2f}（{vt}）")
                lines_h.append("")
            if diff_txt:
                lines_h.append("溢价(vs上金所)：" + diff_txt)
            if pushplus(f"📈 金价行情 {bj.tm_hour:02d}:00", "\n\n".join(lines_h)):
                state["hourly_key"] = hh_key
                hourly_sent = True

    if (bj.tm_hour, bj.tm_min) >= EVENING_REPORT and not is_weekend \
            and state.get("evening_date") != today:
        # 每日21:30档：当日各银行最高价/最低价（带时间）
        lines_e = ["### 每日金价回顾（当日高低）", ""]
        try:
            if mp_ok:
                daily = get_daily()
                summ = (daily.get("today") or {}).get("summary") or {}
                for code, cname, spec in SHOW:
                    if not cname.startswith(BANK_PREFIX):
                        continue
                    info = (summ.get(code) or {}).get(spec) or {}
                    hi, lo = info.get("high"), info.get("low")
                    if hi is None or lo is None:
                        continue
                    try:
                        hi, lo = float(hi), float(lo)
                    except (TypeError, ValueError):
                        continue
                    ht = (info.get("high_time") or "")[11:16]
                    lt = (info.get("low_time") or "")[11:16]
                    lines_e.append(f"**{cname} {spec}**：最高 {hi:.2f}（{ht}）／ 最低 {lo:.2f}（{lt}）")
            else:
                lines_e.append("⚠️ 小黄鱼接口令牌已过期，今日4家实时银行高低价暂缺（其余银行牌价正常）")
                lines_e.append("")
            # 补充银行（每日定盘价，无日内高低，报当日牌价+更新时间）；web 复用主流程抓取结果
            try:
                if web:
                    lines_e.append("**其他银行牌价（每日定盘）**")
                    for short, (v, vt) in web.items():
                        lines_e.append(f"{short}：{v:.2f}（牌价{vt}）")
                    lines_e.append("")
                else:
                    lines_e.append("（其他银行牌价暂缺）")
            except Exception as e:
                lines_e.append("（其他银行牌价暂缺）")
                print("晚报补充行情失败（跳过该节）:", e)
            lines_e.append(f"数据时间 {data_time}")
            if notify(f"📊 每日金价回顾 {today[5:]}", "\n\n".join(lines_e)):
                state["evening_date"] = today  # 推送成功才标记，失败下小时重试
            else:
                print("日报推送失败，下小时重试")
        except Exception as e:
            print("晚间日报生成失败（下小时重试）:", e)
    if not alerts and not hourly_sent and (state.get("evening_date") == today or is_weekend or (bj.tm_hour, bj.tm_min) < EVENING_REPORT):
        print("非事件提醒，跳过推送（仅跌破/收复765时提醒）")
    json.dump(state, open(STATE, "w"), ensure_ascii=False)

    # ── 6. 网页报告 ──
    trs = "\n".join(
        f'<tr class="{cls}"><td>{label}</td><td>{v:.2f}</td><td>{delta}</td></tr>'
        for label, v, delta, cls in rows)
    # history 已在 main 开头加载
    # 只在数据完整有效时记录历史：降级(仅定盘价)、时间异常(空/截断)一律不写入，避免污染走势
    _hist_ok = mp_ok and isinstance(data_time, str) and re.match(r'^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$', data_time) and len(cur) >= 5
    if _hist_ok and (not history or history[-1].get("time") != data_time):
        history.append({"time": data_time, "prices": cur, "alerts": bool(alerts)})
    history = history[-2000:]
    # JSONL 格式：每行一条记录。相比单行大 JSON，git 可只存储新增行(delta)，
    # 避免每 10 分钟提交一次时把 700KB 整文件重新压入历史导致仓库快速膨胀。
    with open(HISTORY, "w") as _hf:
        _hf.write("\n".join(json.dumps(x, ensure_ascii=False) for x in history))
    # 列固定：用"标准品种顺序 + 本轮出现的补充品种"，避免某轮缺数据时表格列来回跳动
    _std = [(f"{cn} {sp}" if sp else cn + UNIT.get(code, "")) for code, cn, sp in SHOW]
    labels = _std + [l for l in (r[0] for r in rows) if l not in _std]
    hist_rows = "\n".join(
        "<tr><td>%s</td>%s</tr>" % (h["time"], "".join(
            "<td>%s</td>" % h["prices"].get(l, "-") for l in labels))
        for h in reversed(history[-48:]))
    head = "".join(f"<th>{l}</th>" for l in labels)
    alert_banner = ('<div style="background:#5c1a1a;border:1px solid #ff6b6b;padding:12px;border-radius:8px;margin-bottom:16px">'
                    + "<br>".join(a.replace("**", "") for a in alerts) + "</div>") if alerts else ""
    # 令牌过期/接口异常时，页面顶部常驻红色告警条（数据为最后一次成功采集）
    try:
        _le = state.get("last_error") or {}
        if _le and _le.get("code"):
            _head_txt = "🔴 监控已中断" if not mp_ok else "🟡 主数据源异常"
            alert_banner = ('<div style="background:#5c1a1a;border:2px solid #ff6b6b;padding:14px;border-radius:8px;margin-bottom:16px">'
                            '<b>' + _head_txt + '</b><br>'
                            + _le.get("msg", "") +
                            '<br><span style="color:#ffb3b3;font-size:13px">首次发生：' + _le.get("time", "") +
                            (' ｜ 下方为最后一次成功采集的完整数据' if not mp_ok else ' ｜ 4家实时银行为最后成功采集值，9家定盘价正常') +
                            '</span></div>') + alert_banner
    except Exception:
        pass
    html = f"""<!DOCTYPE html><html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="refresh" content="600">
<title>小黄鱼金价监控</title><style>
body{{font-family:-apple-system,"Microsoft YaHei",sans-serif;background:#111;color:#eee;margin:0;padding:24px}}
h1{{font-size:20px;margin:0 0 4px}}.time{{color:#888;font-size:13px;margin-bottom:16px}}
table{{border-collapse:collapse;width:100%;max-width:560px;margin-bottom:24px}}
td,th{{padding:10px 12px;border-bottom:1px solid #333;text-align:left;font-size:15px}}
tr:nth-child(even){{background:#1a1a1a}}.up{{color:#ff6b6b}}.down{{color:#51cf66}}.gold{{color:#ffd43b}}
.diff{{color:#aaa;font-size:13px;max-width:560px;margin-bottom:24px}}
.scroll{{overflow-x:auto}}
</style></head><body>
<h1><span class="gold">◆</span> 小黄鱼数据工坊 · 金价监控</h1>
<div class="time">数据时间：<span id="dt">{data_time}</span><span id="stale"></span> ｜ 每10分钟检测；跌破/收复765微信提醒；工作日8-20点每小时行情；每日21:30晚报</div>
{alert_banner}
<table><tr><th>品种</th><th>价格</th><th>变化</th></tr>{trs}</table>
<h1 style="font-size:16px">近期走势（最近48次采集）</h1>
<div class="scroll"><table><tr><th>时间</th>{head}</tr>{hist_rows}</table></div>
<script>
// 前端判断数据新鲜度：若采集时间早于当前 25 分钟以上，顶部标红提示（防止断更时误以为实时）
(function(){{
  var dt=document.getElementById('dt'), st=document.getElementById('stale');
  if(!dt||!st) return;
  var raw=(dt.textContent||'').trim().slice(0,19);
  var t=new Date(raw.replace(/-/g,'/')); 
  if(isNaN(t.getTime())) return;
  var min=Math.floor((Date.now()-t.getTime())/60000);
  if(min>=25){{ st.innerHTML=' ｜ <span style="color:#ff8787">⚠ 数据已 '+min+' 分钟未更新</span>'; }}
}})();
</script>
</body></html>"""
    open(HTML, "w").write(html)

if __name__ == "__main__":
    main()
