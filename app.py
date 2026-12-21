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
    if ma20 is None or high_52w is None:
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
