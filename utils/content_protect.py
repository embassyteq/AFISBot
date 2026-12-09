import streamlit as st
import streamlit.components.v1 as components


def protect_site_contents() -> None:
    st.markdown(
        """
        <style>
        html, body, [data-testid="stApp"], [data-testid="stAppViewContainer"],
        div, span, p, h1, h2, h3, h4, label, button {
            -webkit-user-select: none !important;
            -moz-user-select: none !important;
            -ms-user-select: none !important;
            user-select: none !important;
            -webkit-touch-callout: none !important;
        }
        input, textarea, [data-afis-selectable="true"] {
            -webkit-user-select: text !important;
            user-select: text !important;
            -webkit-touch-callout: default !important;
        }
        img, svg, [data-testid="stImage"] img {
            pointer-events: none !important;
            -webkit-user-drag: none !important;
            user-drag: none !important;
            -webkit-touch-callout: none !important;
        }
        </style>
        """,
        unsafe_allow_html=True,
    )
    components.html(
        """
        <script>
        (function lockSiteInteraction() {
            const doc = window.parent.document;
            if (doc.documentElement.dataset.afisProtected === "1") return;
            doc.documentElement.dataset.afisProtected = "1";

            doc.addEventListener("contextmenu", function(e) { e.preventDefault(); }, true);
            doc.addEventListener("dragstart", function(e) {
                if (e.target && (e.target.tagName === "IMG" || e.target.tagName === "SVG")) e.preventDefault();
            }, true);
            doc.addEventListener("keydown", function(e) {
                if (
                    e.key === "F12" ||
                    (e.ctrlKey && e.shiftKey && ["I", "J", "C", "i", "j", "c"].includes(e.key)) ||
                    (e.ctrlKey && ["U", "u", "S", "s"].includes(e.key))
                ) e.preventDefault();
            }, true);
        })();
        </script>
        """,
        height=0,
    )

def render_copy_box(label: str, value: str, key_id: str) -> None:
    safe_val = (
        str(value)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&#39;")
    )
    components.html(
        f"""
        <!DOCTYPE html>
        <html>
        <head>
        <style>
            * {{ box-sizing: border-box; margin: 0; padding: 0; }}
            body {{ background: transparent; font-family: sans-serif; overflow: hidden; }}
            .box {{
                display: flex;
                align-items: center;
                justify-content: space-between;
                background: #0A0A0A;
                border: 1px solid #333333;
                border-radius: 8px;
                padding: 10px 12px;
                width: 100%;
            }}
            .text-wrap {{
                overflow: hidden;
                text-overflow: ellipsis;
                white-space: nowrap;
                padding-right: 10px;
            }}
            .lbl {{ font-size: 11px; color: #9CA3AF; margin-bottom: 2px; }}
            .val {{
                font-size: 14px;
                color: #FFFFFF;
                font-family: monospace;
                overflow: hidden;
                text-overflow: ellipsis;
                user-select: text;
                -webkit-user-select: text;
            }}
            button {{
                background: #1F2937;
                color: #FFFFFF;
                border: 1px solid #4B5563;
                border-radius: 6px;
                padding: 7px 12px;
                font-size: 12px;
                font-weight: 600;
                cursor: pointer;
                flex-shrink: 0;
            }}
        </style>
        </head>

        <body>
            <div class="box">
                <div class="text-wrap">
                    <div class="lbl">{label}</div>
                    <div id="val" class="val">{safe_val}</div>
                </div>
                <button id="copyBtn" type="button">📋 Copy</button>
            </div>
            <script>
                document.getElementById("copyBtn").addEventListener("click", function() {{
                    const btn = this;
                    const txt = document.getElementById("val").innerText;
                    const done = () => {{
                        btn.innerText = "✅ Copied";
                        btn.style.borderColor = "#10B981";
                        btn.style.color = "#10B981";
                        setTimeout(() => {{
                            btn.innerText = "📋 Copy";
                            btn.style.borderColor = "#4B5563";
                            btn.style.color = "#FFFFFF";
                        }}, 2000);
                    }};
                    const fallback = () => {{
                        const ta = document.createElement("textarea");
                        ta.value = txt;
                        ta.style.position = "fixed";
                        ta.style.opacity = "0";
                        document.body.appendChild(ta);
                        ta.focus();
                        ta.select();
                        try {{ document.execCommand("copy"); done(); }} catch (e) {{}}
                        document.body.removeChild(ta);
                    }};
                    if (navigator.clipboard && window.isSecureContext) {{
                        navigator.clipboard.writeText(txt).then(done).catch(fallback);
                    }} else {{
                        fallback();
                    }}
                }});
            </script>
        </body>
        </html>
        """,
        height=64,
    )
