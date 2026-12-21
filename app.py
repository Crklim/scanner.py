import streamlit as st
import pandas as pd
import numpy as np
import requests
import re
import io
from datetime import datetime
import plotly.graph_objects as go

# --- 1. 페이지 기본 설정 ---
st.set_page_config(
    page_title="수급 퀀트 레이더 대시보드",
    page_icon="📈",
    layout="wide",
    initial_sidebar_state="expanded"
)

# --- 2. 텔레그램 발송 유틸 ---
def send_telegram_alert(token, chat_id, message):
    if not token or not chat_id:
        return False, "토큰 또는 Chat ID가 설정되지 않았습니다."
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": message,
        "parse_mode": "Markdown"
    }
    try:
        res = requests.post(url, json=payload, timeout=5)
        if res.status_code == 200:
            return True, "전송 성공"
        return False, f"오류 코드: {res.status_code}"
    except Exception as e:
        return False, str(e)


# ==========================================
# 3. 미국 주식 연산 (CBOE + Stooq / 진단 상태 포함)
# ==========================================
@st.cache_data(ttl=300)
def get_us_stock_data(ticker_symbol):
    ticker_symbol = ticker_symbol.upper().strip()
    current_price, ma20, std20, z_score = None, None, None, 0.0
    high_52w, low_52w, ma200, pos_52w, disp_200 = None, None, None, None, None
    hist_len = 0
    opt_status = "OK"

    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36'
    }

    # 1) 주가 이력 조회 (Stooq 데이터망)
    try:
        stooq_url = f"https://stooq.com/q/d/l/?s={ticker_symbol.lower()}.us&i=d"
        res_stooq = requests.get(stooq_url, headers=headers, timeout=6)
        if res_stooq.status_code == 200 and 'Date' in res_stooq.text and 'Close' in res_stooq.text:
            df_hist = pd.read_csv(io.StringIO(res_stooq.text))
            df_hist.columns = [c.capitalize() for c in df_hist.columns]
            df_hist['Date'] = pd.to_datetime(df_hist['Date'])
            df_hist = df_hist.sort_values('Date').dropna(subset=['Close']).reset_index(drop=True)
            hist_len = len(df_hist)

            if hist_len >= 20:
                current_price = float(df_hist['Close'].iloc[-1])
                ma20 = float(df_hist['Close'].rolling(20).mean().iloc[-1])
                std20 = float(df_hist['Close'].rolling(20).std().iloc[-1])

                df_1y = df_hist.tail(250)
                high_52w = float(df_1y['High'].max()) if 'High' in df_1y.columns else float(df_1y['Close'].max())
                low_52w = float(df_1y['Low'].min()) if 'Low' in df_1y.columns else float(df_1y['Close'].min())
                if hist_len >= 200:
                    ma200 = float(df_hist['Close'].rolling(200).mean().iloc[-1])
    except Exception:
        pass

# 2) Stooq 지연 시 Yahoo v8 Chart 백업
    if ma20 is None or high_52w is None or ma200 is None:
        try:
            chart_url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker_symbol}?range=1y&interval=1d"
            res_chart = requests.get(chart_url, headers=headers, timeout=6)
            if res_chart.status_code == 200:
                quote = res_chart.json()['chart']['result'][0]['indicators']['quote'][0]
                closes = [c for c in quote.get('close', []) if c is not None]
                highs = [h for h in quote.get('high', []) if h is not None]
                lows = [l for l in quote.get('low', []) if l is not None]
                hist_len = len(closes)
                if hist_len >= 20:
                    s_close = pd.Series(closes)
                    current_price = float(s_close.iloc[-1])
                    ma20 = float(s_close.rolling(20).mean().iloc[-1])
                    std20 = float(s_close.rolling(20).std().iloc[-1])
                    high_52w = float(max(highs)) if highs else float(s_close.max())
                    low_52w = float(min(lows)) if lows else float(s_close.min())
                    if hist_len >= 200:
                        ma200 = float(s_close.rolling(200).mean().iloc[-1])
        except Exception:
            pass

    # 3) 옵션 체인 및 Max Pain (CBOE 거래소 직결)
    max_pain, call_wall, put_wall = None, None, None
    calls_df, puts_df, selected_exp = None, None, None

    try:
        cboe_url = f"https://cdn.cboe.com/api/global/delayed_quotes/options/{ticker_symbol}.json"
        res = requests.get(cboe_url, headers=headers, timeout=8)
        if res.status_code != 200:
            opt_status = f"HTTP {res.status_code}"
        else:
            cboe_data = res.json().get('data', {})
            cboe_price = float(cboe_data.get('current_price', 0.0) or 0.0)
            if cboe_price > 0:
                current_price = cboe_price

            raw_options = cboe_data.get('options') or []
            if not raw_options:
                opt_status = "EMPTY_OPTIONS"
            else:
                parsed_list = []
                pattern = re.compile(r'^([A-Za-z0-9]+)(\d{2})(\d{2})(\d{2})([CP])(\d{8})$')
                for opt in raw_options:
                    sym = str(opt.get('option', '')).strip()
                    m = pattern.match(sym)
                    if m:
                        yy = int(m.group(2)) + 2000
                        mm = int(m.group(3))
                        dd = int(m.group(4))
                        exp_str = f"{yy:04d}-{mm:02d}-{dd:02d}"
                        opt_type = 'call' if m.group(5) == 'C' else 'put'
                        strike = int(m.group(6)) / 1000.0
                        oi = float(opt.get('open_interest', 0) or 0)
                        parsed_list.append({
                            'exp_date': exp_str,
                            'type': opt_type,
                            'strike': strike,
                            'openInterest': oi
                        })

                if not parsed_list:
                    opt_status = "REGEX_MISMATCH"
                else:
                    df_all = pd.DataFrame(parsed_list)
                    today_str = datetime.now().strftime('%Y-%m-%d')
                    future_exps = sorted([d for d in df_all['exp_date'].unique() if d >= today_str])
                    exp_candidates = future_exps if future_exps else sorted(df_all['exp_date'].unique())

                    selected_exp = None
                    for exp in exp_candidates:
                        sub = df_all[df_all['exp_date'] == exp]
                        if sub['openInterest'].sum() > 0:
                            selected_exp = exp
                            break
                    if selected_exp is None:
                        selected_exp = exp_candidates[0]

                    target_df = df_all[df_all['exp_date'] == selected_exp]
                    calls_df = target_df[target_df['type'] == 'call'][['strike', 'openInterest']].reset_index(drop=True)
                    puts_df = target_df[target_df['type'] == 'put'][['strike', 'openInterest']].reset_index(drop=True)

                    all_strikes = sorted(list(set(calls_df['strike']).union(set(puts_df['strike']))))
                    total_loss = {}
                    for s in all_strikes:
                        c_loss = np.maximum(0, s - calls_df['strike']) * calls_df['openInterest']
                        p_loss = np.maximum(0, puts_df['strike'] - s) * puts_df['openInterest']
                        total_loss[s] = c_loss.sum() + p_loss.sum()

                    if total_loss and (calls_df['openInterest'].sum() + puts_df['openInterest'].sum() > 0):
                        max_pain = min(total_loss, key=total_loss.get)
                    if not calls_df.empty and calls_df['openInterest'].sum() > 0:
                        call_wall = calls_df.loc[calls_df['openInterest'].idxmax()]['strike']
                    if not puts_df.empty and puts_df['openInterest'].sum() > 0:
                        put_wall = puts_df.loc[puts_df['openInterest'].idxmax()]['strike']

                    if max_pain is None:
                        opt_status = "PARSE_OR_OI_ZERO"
    except Exception as e:
        opt_status = f"ERR: {type(e).__name__}"

    # 4) 지표 정규화
    if current_price and ma20 and std20 and std20 > 0:
        z_score = (current_price - ma20) / std20
    if current_price and high_52w and low_52w and high_52w > low_52w:
        pos_52w = ((current_price - low_52w) / (high_52w - low_52w)) * 100.0
    if current_price and ma200 and ma200 > 0:
        disp_200 = ((current_price - ma200) / ma200) * 100.0

    if current_price is None:
        return None

    return {
        'price': current_price,
        'ma20': ma20 if ma20 is not None else current_price,
        'z_score': z_score,
        'exp_date': selected_exp,
        'max_pain': max_pain,
        'call_wall': call_wall,
        'put_wall': put_wall,
        'calls': calls_df,
        'puts': puts_df,
        'high_52w': high_52w,
        'low_52w': low_52w,
        'pos_52w': pos_52w,
        'disp_200': disp_200,
        'opt_status': opt_status,
        'hist_len': hist_len
    }
# ==========================================
# 4. 한국 주식 연산 (네이버 금융 300일 시세)
# ==========================================
@st.cache_data(ttl=300)
def get_kr_stock_data(ticker_symbol):
    code = re.sub(r'[^0-9]', '', str(ticker_symbol))
    if not code:
        return None

    url = f"https://fchart.stock.naver.com/sise.nhn?symbol={code}&timeframe=day&count=300&requestType=0"
    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36'
    }

    try:
        res = requests.get(url, headers=headers, timeout=6)
        if res.status_code != 200:
            return None

        items = re.findall(r'<item data="([^"]+)"', res.text)
        if not items:
            return None

        records = [line.split('|') for line in items]
        df = pd.DataFrame(records, columns=['Date', 'Open', 'High', 'Low', 'Close', 'Volume'])
        for col in ['Open', 'High', 'Low', 'Close', 'Volume']:
            df[col] = pd.to_numeric(df[col], errors='coerce')

        df['Date'] = pd.to_datetime(df['Date'], format='%Y%m%d')
        df = df.dropna().sort_values('Date').reset_index(drop=True)
        df.index = df['Date']

        if len(df) < 20:
            return None

        current_price = float(df['Close'].iloc[-1])
        ma20 = float(df['Close'].rolling(20).mean().iloc[-1])
        std20 = float(df['Close'].rolling(20).std().iloc[-1])
        z_score = (current_price - ma20) / std20 if std20 > 0 else 0.0

        # 52주 고저점 및 200일선
        df_1y = df.tail(250)
        high_52w = float(df_1y['High'].max())
        low_52w = float(df_1y['Low'].min())
        pos_52w = ((current_price - low_52w) / (high_52w - low_52w)) * 100.0 if high_52w > low_52w else 50.0

        ma200 = float(df['Close'].rolling(200).mean().iloc[-1]) if len(df) >= 200 else None
        disp_200 = ((current_price - ma200) / ma200) * 100.0 if ma200 else None

        # 매물대 분석
        counts, bin_edges = np.histogram(df['Close'].tail(90), bins=15, weights=df['Volume'].tail(90))
        bin_centers = (bin_edges[:-1] + bin_edges[1:]) / 2
        above = bin_centers[bin_centers >= current_price]
        above_vol = counts[bin_centers >= current_price]
        below = bin_centers[bin_centers < current_price]
        below_vol = counts[bin_centers < current_price]

        resistance = float(above[np.argmax(above_vol)]) if len(above) > 0 and len(above_vol) > 0 else current_price * 1.05
        support = float(below[np.argmax(below_vol)]) if len(below) > 0 and len(below_vol) > 0 else current_price * 0.95

        return {
            'price': current_price,
            'resistance': resistance,
            'support': support,
            'z_score': z_score,
            'df': df,
            'ohlcv': df,
            'df_ohlcv': df,
            'high_52w': high_52w,
            'low_52w': low_52w,
            'pos_52w': pos_52w,
            'disp_200': disp_200
        }
    except Exception:
        return None


# ==========================================
# 5. 사이드바 설정
# ==========================================
st.sidebar.header("⚙️ 시스템 및 알림 설정")

default_token = st.secrets.get("TELEGRAM_BOT_TOKEN", "") if hasattr(st, "secrets") else ""
default_chat_id = st.secrets.get("TELEGRAM_CHAT_ID", "") if hasattr(st, "secrets") else ""

bot_token = st.sidebar.text_input("Telegram Bot Token", value=default_token, type="password")
chat_id = st.sidebar.text_input("Telegram Chat ID", value=default_chat_id)
enable_alert = st.sidebar.checkbox("임계치 도달 시 자동 알림 발송", value=True)

if st.sidebar.button("🔔 텔레그램 연결 테스트"):
    success, msg = send_telegram_alert(bot_token, chat_id, "✅ *[수급 퀀트 레이더]* 텔레그램 알림 시스템 정상 연동 완료!")
    if success:
        st
