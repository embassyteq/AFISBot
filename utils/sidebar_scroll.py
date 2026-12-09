import time
import streamlit as st
import streamlit.components.v1 as components


def force_page_top():
    components.html(
        """
        <script>
            if ('scrollRestoration' in window.parent.history) {
                window.parent.history.scrollRestoration = 'manual';
            }
            const resetScroll = () => {
                window.parent.scrollTo(0, 0);
                const containers = window.parent.document.querySelectorAll(
                    'section.main, [data-testid="stAppViewContainer"], [data-testid="stMain"]'
                );
                containers.forEach(el => { el.scrollTop = 0; });
            };
            resetScroll();
            setTimeout(resetScroll, 50);
            setTimeout(resetScroll, 150);
        </script>
        """,
        height=0,
    )


def inject_sidebar_css():
    st.markdown(
        """
        <style>
        section[data-testid="stSidebar"] {
            width: 35vw !important;
            min-width: 240px !important;
            max-width: 380px !important;
            transition: transform 0.22s ease-out !important;
        }
        button[data-testid="stExpandSidebarButton"],
        div[data-testid="collapsedControl"] button,
        button[data-testid="stSidebarCollapseButton"],
        [data-testid="stSidebarHeader"] button {
            touch-action: manipulation !important;
            cursor: pointer !important;
            width: 30px !important;
            height: 30px !important;
            min-width: 30px !important;
            min-height: 30px !important;
            max-width: 30px !important;
            max-height: 30px !important;
            padding: 0px !important;
        }
        </style>
        """,
        unsafe_allow_html=True,
    )


def close_sidebar_drawer():
    nonce = str(time.time())
    components.html(
        f"""
        <!-- {nonce} -->
        <script>
        (function forceCloseSidebar() {{
            const doc = window.parent.document;
            const sidebar = doc.querySelector('section[data-testid="stSidebar"]');
            if (sidebar) {{
                sidebar.style.setProperty('transform', 'translateX(-100%)', 'important');
                sidebar.style.setProperty('visibility', 'hidden', 'important');
            }}
            const tryCollapse = () => {{
                const sb = doc.querySelector('section[data-testid="stSidebar"]');
                if (!sb) return false;
                const btn = doc.querySelector(
                    '[data-testid="stSidebarCollapseButton"] button, button[data-testid="stSidebarCollapseButton"], [data-testid="stSidebarHeader"] button, section[data-testid="stSidebar"] button[aria-label*="Close"]'
                );
                if (sb.getAttribute('aria-expanded') === 'false') {{
                    sb.style.removeProperty('transform');
                    sb.style.removeProperty('visibility');
                    return true;
                }}
                if (btn) btn.click();
                return false;
            }};
            let attempts = 0;
            const timer = setInterval(() => {{
                attempts++;
                if (tryCollapse() || attempts > 35) {{
                    const sb = doc.querySelector('section[data-testid="stSidebar"]');
                    if (sb) {{
                        sb.style.removeProperty('transform');
                        sb.style.removeProperty('visibility');
                    }}
                    clearInterval(timer);
                }}
            }}, 40);
        }})();
        </script>
        """,
        height=0,
    )


def reset_widget_states(keys: list[str]):
    for k in keys:
        if k in st.session_state:
            del st.session_state[k]
