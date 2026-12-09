import streamlit as st


def enforce_mobile_only() -> None:
    try:
        headers = st.context.headers or {}
        ua = str(headers.get("User-Agent", "")).lower()
    except Exception:
        ua = ""

    # Allow Railway health checks / internal probes
    if not ua or "railway" in ua or "healthcheck" in ua or "kube-probe" in ua:
        return

    mobile_tokens = (
        "android",
        "iphone",
        "ipad",
        "ipod",
        "mobile",
        "blackberry",
        "opera mini",
        "iemobile",
    )

    if not any(token in ua for token in mobile_tokens):
        st.markdown(
            """
            <style>
                section[data-testid="stSidebar"], header[data-testid="stHeader"] {
                    display: none !important;
                }
                .mobile-lock-box {
                    max-width: 420px;
                    margin: 15vh auto;
                    padding: 28px 22px;
                    background: #0A0A0A;
                    border: 1px solid #333333;
                    border-radius: 14px;
                    text-align: center;
                    color: #FFFFFF;
                    font-family: sans-serif;
                }
            </style>
            <div class="mobile-lock-box">
                <h2>📱 Mobile Access Only</h2>
                <p><strong>AFISBot</strong> is built exclusively for mobile devices.<br><br>
                Please open this link on your <strong>Android</strong> or <strong>iPhone</strong> browser to continue.</p>
            </div>
            """,
            unsafe_allow_html=True,
        )
        st.stop()
