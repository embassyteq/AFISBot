import streamlit as st


def remove_top_bottom_space() -> None:
    """Collapses hidden style/iframe blocks at the top of app.py so the header sits inline with the theme icon."""
    st.markdown(
        """
        <style>
        /* 1. Hide all scrollbars globally */
        *,
        html,
        body,
        [data-testid="stApp"],
        [data-testid="stAppViewContainer"],
        section[data-testid="stMain"],
        section[data-testid="stSidebar"],
        div[data-testid="stDialog"] [role="dialog"],
        div[data-testid="stDialog"] [role="dialog"] * {
            scrollbar-width: none !important;
            -ms-overflow-style: none !important;
        }
        *::-webkit-scrollbar,
        html::-webkit-scrollbar,
        body::-webkit-scrollbar,
        div[data-testid="stDialog"] [role="dialog"]::-webkit-scrollbar,
        div[data-testid="stDialog"] [role="dialog"] *::-webkit-scrollbar {
            display: none !important;
            width: 0px !important;
            height: 0px !important;
            background: transparent !important;
        }

        /* 2. Keep collapsed sidebar out of layout flow */
        section[data-testid="stSidebar"][aria-expanded="false"] {
            position: fixed !important;
            left: 0px !important;
            top: 0px !important;
            width: 0px !important;
            min-width: 0px !important;
            max-width: 0px !important;
            overflow: hidden !important;
            pointer-events: none !important;
        }

        /* 3. Root containers */
        html,
        body,
        #root,
        .stApp,
        [data-testid="stApp"],
        [data-testid="stAppViewContainer"],
        [data-testid="stMain"],
        section[data-testid="stMain"] {
            margin-top: 0px !important;
            padding-top: 0px !important;
            top: 0px !important;
            width: 100% !important;
            max-width: 100% !important;
            overflow-x: hidden !important;
        }

        /* 4. Exact 8px top offset to align flush with navbar buttons */
        [data-testid="stAppViewBlockContainer"],
        [data-testid="stMainBlockContainer"],
        .block-container,
        .stMainBlockContainer {
            margin-top: 0px !important;
            padding-top: 8px !important;
            padding-bottom: 1.4rem !important;
            width: 100% !important;
            max-width: 100% !important;
        }

        /* 5. Collapse invisible style, 0-height script, & fixed theme-button wrapper containers */
        div[data-testid="stElementContainer"]:has(style),
        div[data-testid="stElementContainer"]:has(iframe[height="0"]),
        div[data-testid="stElementContainer"]:has(iframe[style*="height: 0"]),
        div[data-testid="stElementContainer"]:has(iframe[style*="height:0"]),
        div[data-testid="stElementContainer"]:has(div[data-testid="stCustomComponentV1"]),
        div[data-testid="stMarkdownContainer"]:has(style),
        div[data-testid="stMarkdownContainer"]:empty,
        .element-container:has(style),
        .element-container:has(iframe[height="0"]) {
            display: none !important;
            height: 0px !important;
            min-height: 0px !important;
            margin: 0px !important;
            padding: 0px !important;
        }

        /* Keep copy-box iframes (height=64) visible */
        div[data-testid="stElementContainer"]:has(iframe[height="64"]) {
            display: block !important;
            height: auto !important;
        }

        /* 6. Transparent top header bar */
        header[data-testid="stHeader"],
        [data-testid="stToolbar"],
        [data-testid="stDecoration"],
        [data-testid="stStatusWidget"] {
            top: 0px !important;
            margin-top: 0px !important;
            padding-top: 0px !important;
            background: transparent !important;
        }
        header[data-testid="stHeader"] {
            position: fixed !important;
            left: 0px !important;
            right: 0px !important;
            height: 44px !important;
            z-index: 999990 !important;
            pointer-events: none !important;
        }
        header[data-testid="stHeader"] button {
            pointer-events: auto !important;
        }

        footer, div[data-testid="stBottom"] {
            display: none !important;
            height: 0px !important;
        }
        </style>
        """,
        unsafe_allow_html=True,
    )
